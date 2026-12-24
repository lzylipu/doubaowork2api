from __future__ import annotations

import asyncio
from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from typing import Any

from .accounts import Account, AccountPool
from .offline import OfflineScanError, scan_offline_account


class DesktopScanError(RuntimeError):
    pass


@dataclass(slots=True)
class DesktopScanResult:
    account: Account
    created: bool
    cookie_count: int
    source: str = "offline"


async def scan_desktop_account(
    pool: AccountPool,
    *,
    normalize: Callable[[dict[str, Any]], Awaitable[Any]] | None = None,
) -> DesktopScanResult:
    try:
        identity = await asyncio.to_thread(scan_offline_account)
    except (OfflineScanError, OSError) as exc:
        raise DesktopScanError(str(exc)) from exc
    cookies = identity.cookies
    device_id = identity.device_id
    web_id = identity.web_id
    previous_ids = {account.id for account in pool.accounts}
    document: dict[str, Any] = {
        "device_id": device_id,
        "web_id": web_id,
        "cookies": cookies,
        "client_profile": "desktop",
    }
    if getattr(identity, "client_version", ""):
        document["client_version"] = identity.client_version
    if getattr(identity, "user_agent", ""):
        document["user_agent"] = identity.user_agent
    if cookies.get("s_v_web_id"):
        document["fingerprint"] = cookies["s_v_web_id"]
    if normalize is not None:
        # Same-machine scan used to bypass web-identity completion, unlike
        # JSON/capture import. Normalize before upsert so the stored account is
        # a verified web session rather than a stale desktop profile.
        document = await normalize(document)
    account = await pool.upsert(document)
    return DesktopScanResult(
        account=account,
        created=account.id not in previous_ids,
        cookie_count=len(cookies),
        source="offline",
    )
