"""Canonical account-identity fields shared by import paths.

Chat always uses the desktop work-surface request shape.  The old idea of
rewriting every account into the website's ``app_id=497858 / pc_version=3.x``
identity was wrong: work models are not served on that surface and upstream
answers 710020702.  We keep a captured desktop device id/version when present
and mint stable desktop-compatible ids for cookie-only imports.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .accounts import parse_account_document
from .errors import UpstreamError
from .qr_login import web_context
from .transport import CHAT_AID, WEB_USER_AGENT, is_desktop_pc_version, stable_device_id

ContextFetcher = Callable[[dict[str, str], str], Awaitable[dict[str, Any]]]

# Passport account-info lookup.  Chat uses the same desktop work identity
# (aid 582478) with the canonical work-surface body in protocol.upstream_payload;
# website launch context values (aid 497858 / pc_version 3.x) are never applied
# to chat requests.
PASSPORT_AID = "582478"


async def fetch_web_context(cookies: dict[str, str], user_agent: str) -> dict[str, Any]:
    """Fetch the official chat page and extract its web launch context."""
    async with httpx.AsyncClient(
        cookies=cookies,
        follow_redirects=False,
        timeout=20,
        headers={"User-Agent": user_agent, "Referer": "https://www.doubao.com/"},
    ) as client:
        response = await client.get("https://www.doubao.com/chat/")
        if response.status_code != 200:
            raise ValueError("豆包页面请求失败，请稍后重试。")
        return web_context(response.text)


async def _fetch_passport_user(cookies: dict[str, str], user_agent: str) -> dict[str, Any]:
    async with httpx.AsyncClient(
        cookies=cookies,
        follow_redirects=False,
        timeout=20,
        headers={"User-Agent": user_agent, "Referer": "https://www.doubao.com/"},
    ) as client:
        identity = await client.get(
            "https://www.doubao.com/passport/account/info/v2/",
            params={
                "aid": PASSPORT_AID,
                "real_aid": PASSPORT_AID,
                "account_sdk_source": "web",
                "sdk_version": "2.2.5",
            },
        )
        if identity.status_code != 200:
            raise ValueError("豆包登录状态校验失败，请重新复制 Cookie。")
        try:
            user = identity.json().get("data", {})
        except ValueError:
            user = {}
        return user if isinstance(user, dict) else {}


async def complete_import_document(
    document: Any,
    *,
    context_fetcher: ContextFetcher = fetch_web_context,
) -> Any:
    """Validate the cookie and attach canonical desktop work identity fields.

    ``context_fetcher`` is accepted for backwards compatibility but is not
    consulted: the website launch context (aid 497858 / pc_version 3.x) must
    never overwrite the desktop work identity used for chat.
    """
    _ = context_fetcher
    if not isinstance(document, dict):
        return document
    account = parse_account_document(document)
    merged = dict(document)
    target = dict(merged["account"]) if isinstance(merged.get("account"), dict) else dict(merged)
    fingerprint = account.cookies.get("s_v_web_id") or account.fingerprint or ""
    if fingerprint:
        target["fingerprint"] = fingerprint
    try:
        user = await _fetch_passport_user(account.cookies, WEB_USER_AGENT)
        uid = str(user.get("user_id_str") or user.get("user_id") or "")
        if not uid.isdigit() or int(uid) <= 0:
            raise ValueError("豆包返回未登录：Cookie 不完整或已过期，请重新登录后复制。")
    except UpstreamError as exc:
        raise ValueError(str(exc)) from None
    except httpx.HTTPError:
        # Callers that deliberately need an offline/unverified account must
        # set complete_context=False instead of silently keeping stale fields.
        raise ValueError("无法连接豆包服务，请稍后重试；如需离线导入请显式关闭上下文补全。") from None
    except ValueError:
        raise

    identity_id = str(target.get("identity_id") or "").strip()
    if not identity_id and uid:
        enterprise = str(user.get("passport_enterprise_user_type") or "0")
        identity_id = f"{uid}:{enterprise}"
    if not str(target.get("name") or "").strip():
        target["name"] = str(user.get("name") or "导入账号")[:128]

    raw_profile = str(account.client_profile or "desktop").strip().lower()
    raw_version = str(account.client_version or "").strip()
    raw_ua = str(account.user_agent or "").strip()
    # Old v1.2/v1.3 imports overwrote captured desktop fields with website
    # values (profile=web, app_id=497858, pc_version=3.x and a browser UA).
    # Recognise that shape and rebuild a clean desktop identity instead of
    # carrying the broken values forward.
    was_web_normalized = (
        raw_profile == "web"
        or account.app_id == "497858"
        or raw_version.startswith("3.")
    )
    captured_desktop = (not was_web_normalized) and (
        is_desktop_pc_version(raw_version)
        or "SamanthaDoubao" in raw_ua
        or bool(str(account.device_id or "").strip())
    )
    seed = identity_id or account.id or account.web_id or "doubao-account"
    device_id = str(account.device_id or "").strip()
    if not device_id or (was_web_normalized and not captured_desktop):
        device_id = stable_device_id(seed)
    web_id = str(account.web_id or "").strip() or stable_device_id(seed + ":web")
    client_version = raw_version if is_desktop_pc_version(raw_version) else ""
    user_agent = raw_ua if "SamanthaDoubao" in raw_ua else ""

    target.update({
        "cookies": account.cookies,
        "device_id": device_id,
        "web_id": web_id,
        "identity_id": identity_id,
        "client_profile": "desktop",
        "app_id": CHAT_AID,
        "client_version": client_version,
        "user_agent": user_agent,
        "fingerprint": fingerprint,
        "identity_source": "captured" if captured_desktop else "derived",
    })
    if isinstance(merged.get("account"), dict):
        merged["account"] = target
        return merged
    return target
