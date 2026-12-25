from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlencode

import httpx

from .accounts import Account
from .config import Settings
from .errors import (
    AccountBusyError,
    UpstreamAuthError,
    UpstreamChallengeError,
    UpstreamError,
    UpstreamRateLimitError,
)

logger = logging.getLogger(__name__)

# Canonical work-chat identity.  The desktop work models live on the work
# surface (agent_mode=1 / conversation_mode=2); the web page's aid 497858 and
# pc_version 3.x are a different surface and make upstream reject the work
# model keys with 710020702.  All chat requests therefore use the desktop work
# client query shape regardless of how the cookie was imported.
CHAT_AID = "582478"
DEFAULT_PC_VERSION = "2.38.7"
DEFAULT_RUNTIME_VERSION = "3.48.1"
DEFAULT_CHROMIUM_VERSION = "147.0.7727.149"
DESKTOP_PRODUCT = "SamanthaDoubaoWork"

# Plain browser UA is only used for login/passport pages, never for chat.
WEB_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/147.0.0.0 Safari/537.36"
)


def stable_device_id(seed: str) -> str:
    """Deterministic 16-digit device id for cookie-only accounts.

    Old builds overwrote captured desktop device ids with the web session's
    web_id.  Deriving from the account id repairs those accounts once, without
    rotating identity on every restart.
    """
    value = int(hashlib.sha256(str(seed).encode("utf-8")).hexdigest(), 16)
    return "7" + str(value % 10**15).zfill(15)


def is_desktop_pc_version(value: str) -> bool:
    # Real desktop clients are 2.x today; 3.x values came from the web page
    # launch context written by the broken v1.3.x normalization.
    return bool(re.fullmatch(r"2\.\d+(?:\.\d+)*", str(value or "").strip()))


def effective_device_id(account: Account) -> str:
    profile = (account.client_profile or "desktop").lower()
    stored = str(account.device_id or "").strip()
    web_normalized = profile == "web" and (
        str(account.app_id or "") in {"", "497858"}
        or str(account.client_version or "").startswith("3.")
    )
    if stored and not web_normalized:
        return stored
    return stable_device_id(account.id or account.identity_id or account.web_id)


def _chromium_version(user_agent: str) -> str:
    match = re.search(r"Chrome/([0-9.]+)", user_agent or "")
    return match.group(1) if match else DEFAULT_CHROMIUM_VERSION


def effective_pc_version(account: Account, fallback: str = DEFAULT_PC_VERSION) -> str:
    """Select a desktop pc_version, ignoring versions written by web context."""
    stored_ua = str(account.user_agent or "").strip()
    match = re.search(r"SamanthaDoubao[A-Za-z]*/([0-9.]+)", stored_ua)
    if match and is_desktop_pc_version(match.group(1)):
        return match.group(1)
    profile = (account.client_profile or "desktop").lower()
    stored = str(account.client_version or "").strip()
    if profile != "web" and str(account.app_id or "") != "497858" and is_desktop_pc_version(stored):
        return stored
    return fallback if is_desktop_pc_version(fallback) else DEFAULT_PC_VERSION


def desktop_user_agent(account: Account) -> str:
    """Return a desktop-client UA consistent with the account's version."""
    stored = str(account.user_agent or "").strip()
    if "SamanthaDoubao" in stored:
        return stored
    version = effective_pc_version(account)
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{DEFAULT_CHROMIUM_VERSION} Safari/537.36 {DESKTOP_PRODUCT}/{version}"
    )


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    f"Chrome/{DEFAULT_CHROMIUM_VERSION} Safari/537.36 "
    f"{DESKTOP_PRODUCT}/{DEFAULT_PC_VERSION}"
)


def _web_tab_id(account: Account) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"doubaowork-web-tab:{account.id}"))


def _flow_trace(span: int = 1) -> str:
    # Captured desktop client: 04-<16 hex><16 hex>-<16 hex span>-01.
    left = uuid.uuid4().int & ((1 << 53) - 1)
    right = uuid.uuid4().int & ((1 << 53) - 1)
    return f"04-{left:016x}{right:016x}-{span:016x}-01"


def classify_status(status: int, body: str) -> None:
    if status == 401:
        raise UpstreamAuthError(
            "Doubao login is invalid or expired; import a fresh account.",
            code="401",
        )
    if status in {403, 412}:
        raise UpstreamChallengeError(
            f"Doubao rejected the request (HTTP {status}); the account may "
            "require manual verification.",
            code=str(status),
        )
    if status == 429:
        raise UpstreamRateLimitError(
            "Doubao rate limit reached.", code="429"
        )
    if status >= 500:
        raise UpstreamError(
            f"Doubao upstream returned HTTP {status}.", code=str(status)
        )
    if status >= 400:
        detail = body[:500].strip() or "no response body"
        raise UpstreamError(
            f"Doubao upstream returned HTTP {status}: {detail}",
            code=str(status),
        )


def classify_body_error(payload: dict[str, Any]) -> None:
    code = str(payload.get("error_code") or payload.get("code") or payload.get("status_code") or "")
    if code in {"0", "200", ""}:
        if payload.get("_event") == "STREAM_ERROR":
            raise UpstreamError("Doubao reported a stream error.", code="upstream_stream_error")
        return
    if code in {"710012001"}:
        raise UpstreamAuthError(
            "Doubao session was revoked; import a fresh account.", code=code
        )
    if code in {"710022002"}:
        # "当前服务访问频繁" — a frequency block: wait and retry later rather
        # than demanding a human captcha.
        raise UpstreamRateLimitError(
            f"Doubao account is rate limited ({code}).", code=code
        )
    if code in {"710022004", "710010702"}:
        raise UpstreamChallengeError(
            f"Doubao requires account verification ({code}).", code=code
        )
    if code in {"710022005", "710022006"}:
        raise UpstreamRateLimitError(
            f"Doubao account is rate limited ({code}).", code=code
        )
    # STREAM_ERROR may carry internal metadata; expose only its stable code.
    message = "upstream stream error" if payload.get("_event") == "STREAM_ERROR" else (payload.get("message") or payload.get("msg") or "upstream error")
    raise UpstreamError(f"Doubao error {code}: {message}", code=code)


class DirectTransport:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # Never let httpx log full URLs containing device_id / web_id.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        self._clients: dict[str, tuple[str, httpx.AsyncClient]] = {}
        self._clients_lock = asyncio.Lock()
        # Risk control reacts to bursts: serialize every upstream stream per
        # account and leave a gap between turns (overlapping streams are the
        # classic trigger pattern).
        self._pace_locks: dict[str, asyncio.Lock] = {}
        self._next_allowed: dict[str, float] = {}

    def _create_client(self, account: Account) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            # HTTP/1.1 can batch this upstream's SSE headers, events and final
            # marker for tens of seconds. Prefer HTTP/2 via ALPN; httpx still
            # negotiates HTTP/1.1 when the server does not support HTTP/2.
            http2=True,
            timeout=httpx.Timeout(
                self.settings.request_timeout_seconds, connect=20
            ),
            follow_redirects=False,
            cookies=account.cookies,
        )

    async def _client_for(self, account: Account) -> httpx.AsyncClient:
        # Hash the imported credentials, not the client's cookie jar: responses
        # may refresh cookies, while an import must discard the old jar/pool.
        revision = hashlib.sha256(json.dumps(
            [account.cookies, account.device_id, account.web_id, account.device_name,
             account.app_id, account.client_profile, account.client_version, account.fingerprint, account.user_agent,
             repr(self.settings)],
            sort_keys=True,
        ).encode("utf-8")).hexdigest()
        async with self._clients_lock:
            cached = self._clients.get(account.id)
            if cached is not None:
                previous_revision, client = cached
                if previous_revision == revision and not client.is_closed:
                    return client
                await client.aclose()
                del self._clients[account.id]
            client = self._create_client(account)
            self._clients[account.id] = (revision, client)
            return client

    async def configure(self, settings: Settings) -> None:
        async with self._clients_lock:
            await self._close_clients()
            self.settings = settings

    async def forget_accounts(self, account_ids: list[str]) -> None:
        async with self._clients_lock:
            for account_id in account_ids:
                cached = self._clients.pop(account_id, None)
                if cached is not None:
                    await cached[1].aclose()

    async def _close_clients(self) -> None:
        # Attempt every close even if one client fails. On failure, leave the
        # cache available for retry and do not apply a new configuration.
        results = await asyncio.gather(
            *(client.aclose() for _, client in self._clients.values()),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
        self._clients.clear()

    def _query(self, account: Account) -> str:
        """Build the exact query shape captured from the desktop work client."""
        device_id = effective_device_id(account)
        web_id = str(account.web_id or "").strip() or device_id
        version = effective_pc_version(account, self.settings.pc_version)
        effective_ua = desktop_user_agent(account)
        configured_aid = str(self.settings.app_id or "").strip()
        aid = configured_aid if configured_aid and configured_aid != "497858" else CHAT_AID
        params = {
            "aid": aid,
            "real_aid": aid,
            "device_platform": "web",
            "doubao_device_platform": "desktop",
            "language": "zh",
            "os": "windows",
            "pkg_type": "release_version",
            "region": "CN",
            "sys_region": "CN",
            "device_id": device_id,
            "web_id": web_id,
            "tea_uuid": device_id,
            "pc_version": version,
            "doubao_pc_version": version,
            "version_code": "20800",
            "runtime": "web",
            "runtime_version": self.settings.runtime_version or DEFAULT_RUNTIME_VERSION,
            "samantha_web": "1",
            "web_platform": "desktop",
            "use-olympus-account": "1",
            "client_platform": "pc_client",
            "chromium_version": _chromium_version(effective_ua),
            "channel": "win",
            "fp": account.cookies.get("s_v_web_id") or account.fingerprint or f"verify_{device_id}",
            "web_tab_id": _web_tab_id(account),
            "tz_name": "Asia/Shanghai",
        }
        return urlencode(sorted(params.items()))

    def _headers(self, account: Account, payload_bytes: bytes) -> dict[str, str]:
        """Headers from a real desktop /chat/completion capture.

        Extra SDK/debug headers (x-request-id, x-ttnet-*, Origin) are absent
        from the signed/real client shape and are a known bot signal.
        """
        ua = desktop_user_agent(account)
        major = _chromium_version(ua).split(".")[0]
        headers = {
            "content-length": str(len(payload_bytes)),
            "x-flow-trace": _flow_trace(),
            "sec-ch-ua-platform": '"Windows"',
            "sec-ch-ua": f'"Chromium";v="{major}", "Not.A/Brand";v="8"',
            "sec-ch-ua-mobile": "?0",
            "agw-js-conv": "str, str",
            "last-event-id": "undefined",
            "user-agent": ua,
            "content-type": "application/json",
            "accept": "*/*",
            "sec-fetch-site": "cross-site",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
            "referer": f"{self.settings.upstream_base}/",
            "accept-encoding": "gzip, deflate, br, zstd",
            "accept-language": "zh-CN,zh;q=0.9",
            "priority": "u=1, i",
        }
        # Cookie header is supplied by the per-account httpx cookie jar so
        # Set-Cookie rotations from upstream are persisted and sent next turn.
        return headers

    async def stream(
        self, account: Account, payload: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        lock = self._pace_locks.setdefault(account.id, asyncio.Lock())
        interval = max(0.0, float(self.settings.min_request_interval_seconds))
        wait_timeout = max(1.0, float(getattr(self.settings, 'queue_wait_seconds', 60.0)))
        try:
            await asyncio.wait_for(lock.acquire(), timeout=wait_timeout)
        except asyncio.TimeoutError:
            # Do not let a second request hang silently behind a long stream:
            # fail fast with a retryable 429 instead of looking "stuck".
            raise AccountBusyError(
                "Doubao account is still busy with another request; retry shortly.",
                code="account_queue_timeout",
                retry_after=10,
            ) from None
        try:
            wait = self._next_allowed.get(account.id, 0.0) - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            async for item in self._stream_unlocked(account, payload):
                yield item
        except httpx.RequestError as exc:
            # Connect/TLS/read/write failures are upstream availability errors,
            # not programming errors. Keep the public OpenAI error contract and
            # let the service put the affected account into a short cooldown.
            raise UpstreamError(
                f"Doubao network request failed: {exc.__class__.__name__}.",
                code="network_error",
            ) from exc
        finally:
            self._next_allowed[account.id] = time.monotonic() + interval
            lock.release()

    async def _stream_unlocked(
        self, account: Account, payload: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        client = await self._client_for(account)
        payload_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = self._headers(account, payload_bytes)
        url = (
            f"{self.settings.upstream_base}/chat/completion?"
            + self._query(account)
        )
        async with client.stream(
            "POST",
            url,
            headers=headers,
            content=payload_bytes,
        ) as response:
            if response.status_code != 200:
                body = (await response.aread()).decode("utf-8", "replace")
                classify_status(response.status_code, body)
            content_type = response.headers.get("content-type", "")
            if "text/event-stream" not in content_type:
                body = (await response.aread()).decode("utf-8", "replace")
                try:
                    parsed = json.loads(body)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict):
                    classify_body_error(parsed)
                raise UpstreamError(
                    "Doubao returned a non-SSE response "
                    f"({content_type or 'unknown'})."
                )
            event_name, data = '', []
            lines = response.aiter_lines().__aiter__()
            answer_ended_at = None
            received_event = False
            loop = asyncio.get_running_loop()
            idle = max(1.0, float(self.settings.request_timeout_seconds))
            # request_timeout_seconds is a network idle timeout, not a cap on
            # model thinking time: SSE_HEARTBEAT proves the stream is alive.
            # A separate hard ceiling still bounds a truly stuck generation.
            activity_deadline = loop.time() + idle
            total_deadline = loop.time() + max(idle, 3600.0)
            while True:
                try:
                    now = loop.time()
                    wait = min(activity_deadline - now, total_deadline - now)
                    if answer_ended_at is not None:
                        wait = min(wait, 1.0 - (now - answer_ended_at))
                    if wait <= 0:
                        raise asyncio.TimeoutError
                    line = await asyncio.wait_for(anext(lines), wait)
                except (asyncio.TimeoutError, StopAsyncIteration) as exc:
                    if isinstance(exc, StopAsyncIteration):
                        if data:
                            line = ''
                        elif received_event and answer_ended_at is None:
                            raise UpstreamError('上游在完整结束标记之前断开响应。',code='upstream_incomplete_reply') from None
                        else:
                            return
                    else:
                        # A completed answer without a reply-end frame must not
                        # wait for the upstream's long heartbeat-only period.
                        if answer_ended_at is not None:
                            return
                        raise UpstreamError('上游响应等待超时。',code='upstream_timeout') from None
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                    continue
                if line.startswith('data:'):
                    data.append(line[5:].lstrip(' '))
                    if sum(map(len,data)) > 4*1024*1024:
                        raise UpstreamError('上游 SSE 事件过大。',code='upstream_frame_too_large')
                    continue
                if line or not data:
                    continue
                raw = '\n'.join(data).strip()
                data = []
                frame_event, event_name = event_name, ''
                # Every parsed SSE frame, including a bare heartbeat, proves
                # the connection and upstream worker are still alive.
                activity_deadline = loop.time() + idle
                if raw == "[DONE]":
                    return
                if not raw or raw == "{}":
                    continue
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    raise UpstreamError('上游 SSE 事件不是有效 JSON。',code='invalid_upstream_event') from None
                if not isinstance(parsed, dict):
                    continue
                parsed["_event"] = frame_event
                classify_body_error(parsed)
                received_event = True
                yield parsed
                if frame_event == 'SSE_REPLY_END' and parsed.get('end_type') in {3,'3'}:
                    return
                if frame_event == 'SSE_REPLY_END' and parsed.get('end_type') in {1, 2, '1', '2'}:
                    # end_type 1 (older clients, carries msg_finish_attr.brief)
                    # and end_type 2 both mark the answer as ended. Allow a
                    # bounded grace for a following end_type 3 usage frame, but
                    # do not wait forever on heartbeat-only keepalives.
                    answer_ended_at = asyncio.get_running_loop().time()
                elif frame_event in {'CHUNK_DELTA','STREAM_CHUNK','STREAM_MSG_NOTIFY','FULL_MSG_NOTIFY'}:
                    answer_ended_at = None

    async def close(self) -> None:
        async with self._clients_lock:
            await self._close_clients()
