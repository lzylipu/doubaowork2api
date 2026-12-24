"""Canonical account-identity completion shared by every import path.

All account entry points (manual cookie paste, JSON/capture file, cookie
refresh, QR/browser login and same-machine offline scan) must end up with a
web-session identity before the account can be used for chat.  Keeping the
rules here prevents one import path from silently storing a desktop profile
that later triggers ``710022004``.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .accounts import parse_account_document
from .errors import UpstreamError
from .qr_login import web_context
from .transport import WEB_USER_AGENT

ContextFetcher = Callable[[dict[str, str], str], Awaitable[dict[str, Any]]]

# The passport account-info endpoint is called with the desktop passport client
# id.  This is only login-state lookup; chat requests use the web profile
# (app_id / aid = 497858) returned by the official chat page context.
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
    """Validate the cookie and fill a canonical web-session identity.

    Even when device_id/web_id already exist, the official page is consulted so
    app_id / pc_version / client_profile / fingerprint match the cookie that is
    actually being used.  A captured desktop cookie without app_id used to be
    sent as desktop profile with web aid and immediately returned 710022004.
    """
    if not isinstance(document, dict):
        return document
    account = parse_account_document(document)
    merged = dict(document)
    target = dict(merged["account"]) if isinstance(merged.get("account"), dict) else dict(merged)
    fingerprint = account.cookies.get("s_v_web_id") or ""
    if fingerprint:
        target["fingerprint"] = fingerprint
    captured_desktop = str(target.get("client_profile") or "").strip().lower() == "desktop"
    user_agent = account.user_agent or WEB_USER_AGENT
    if "Samantha" in user_agent or "Chrome/" not in user_agent:
        # A web-session identity must not carry the desktop work-client UA
        # (e.g. captured desktop package or an old desktop import).
        user_agent = WEB_USER_AGENT
    try:
        user = await _fetch_passport_user(account.cookies, user_agent)
        uid = str(user.get("user_id_str") or user.get("user_id") or "")
        if not uid.isdigit() or int(uid) <= 0:
            raise ValueError("豆包返回未登录：Cookie 不完整或已过期，请重新登录后复制。")
        context = await context_fetcher(account.cookies, user_agent)
    except UpstreamError as exc:
        raise ValueError(str(exc)) from None
    except httpx.HTTPError:
        # A completed import is a verified import. Callers that deliberately
        # need an offline/unverified account must set complete_context=False
        # instead of silently keeping a stale desktop identity here.
        raise ValueError("无法连接豆包服务，请稍后重试；如需离线导入请显式关闭上下文补全。") from None
    except ValueError:
        # In particular, do not turn "upstream says not logged in" into a
        # successful import merely because device_id/web_id were supplied.
        raise
    target.update(
        {
            "cookies": account.cookies,
            **context,
            "user_agent": user_agent,
            "fingerprint": fingerprint,
        }
    )
    if not account.device_id or captured_desktop:
        # Cookie-only import without a device id, or a captured desktop package
        # (client device id from localStorage): use the official web id so the
        # request looks like a browser session instead of a mismatched desktop.
        target["device_id"] = context["web_id"]
    if not str(target.get("identity_id") or "").strip() and uid:
        enterprise = str(user.get("passport_enterprise_user_type") or "0")
        target["identity_id"] = f"{uid}:{enterprise}"
    if not str(target.get("name") or "").strip():
        target["name"] = str(user.get("name") or "导入账号")[:128]
    if isinstance(merged.get("account"), dict):
        merged["account"] = target
        return merged
    return target