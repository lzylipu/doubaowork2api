from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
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
    UpstreamReplayError,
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


_SECRET_IN_TEXT = re.compile(
    r"(?i)\b(sessionid(?:_ss)?|sid_tt|ttwid|msToken|a_bogus|s_v_web_id|odin_tt)=([^;\s&]+)"
)


def _safe_upstream_text(value: Any, limit: int = 240) -> str:
    """Keep upstream's actionable message, redact cookie-like values."""
    if value is None or isinstance(value, (dict, list)):
        return ""
    text = str(value).replace("\r", " ").replace("\n", " ").strip()
    if not text:
        return ""
    text = _SECRET_IN_TEXT.sub(lambda match: f"{match.group(1)}=***", text)
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _nested_dicts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = [payload]
    for key in ("extra", "data"):
        value = _json_object(payload.get(key))
        if value is not None and value is not payload:
            found.append(value)
            nested_extra = _json_object(value.get("extra"))
            if nested_extra is not None and nested_extra is not value:
                found.append(nested_extra)
    return found


def _json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and 0 < len(value) <= 65536:
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, str):
            return _json_object(parsed)
        return parsed if isinstance(parsed, dict) else None
    return None


def _verify_decision(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return the risk-control verify decision, independent of outer code.

    Real streams carry ``extra.decision`` as a JSON string, e.g.
    {"type":"verify","from":"shark_admin","verify_scene":...,"log_id":...}.
    The outer error code may be 710022004 today or another code (including
    710020702) if upstream changes the wrapper; the decision is authoritative.
    """
    def is_verify(obj: dict[str, Any]) -> bool:
        kind = obj.get("type") or obj.get("kind")
        return str(kind or "").lower() == "verify"
    for root in _nested_dicts(payload):
        for key in ("decision", "extra_decision"):
            decision = _json_object(root.get(key))
            if decision is not None and is_verify(decision):
                return decision
        # Some payloads put the decision fields directly in extra.
        if is_verify(root) and (
            str(root.get("from", "")).lower() == "shark_admin"
            or root.get("verify_scene") is not None
            or root.get("scene") is not None
        ):
            return root
    return None


def _challenge_from_decision(
    code: str, decision: dict[str, Any], payload: dict[str, Any],
) -> UpstreamChallengeError:
    scene = _safe_upstream_text(decision.get("verify_scene") or decision.get("scene"), 80)
    subtype = _safe_upstream_text(decision.get("subtype"), 80)
    decision_from = _safe_upstream_text(decision.get("from"), 40)
    log_id = _safe_upstream_text(
        decision.get("log_id") or payload.get("log_id") or payload.get("logid"), 64
    )
    details = [f"code={code or 'STREAM_ERROR'}"]
    if scene:
        details.append(f"场景={scene}")
    if subtype:
        details.append(f"类型={subtype}")
    if log_id:
        details.append(f"log_id={log_id}")
    message = (
        f"豆包返回风控人工验证（{'，'.join(details)}）。"
        "请在网关所用同一身份/官方客户端完成验证后再试；"
        "若网页已完成验证仍失败，请重新抓取同一客户端的最新 Cookie。"
    )
    return UpstreamChallengeError(
        message,
        code=code or "upstream_challenge",
        verify_scene=scene,
        decision_from=decision_from,
        log_id=log_id,
        from_decision=True,
    )


def _flag(payload: dict[str, Any], key: str) -> Any:
    for root in _nested_dicts(payload):
        if key in root:
            return root[key]
    return None


def _as_flag(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no"}:
        return False
    return None


def _upstream_message(payload: dict[str, Any]) -> str:
    for key in ("error_msg", "error_message", "message", "msg", "detail"):
        text = _safe_upstream_text(payload.get(key))
        if text:
            return text
    for root in _nested_dicts(payload):
        for key in ("error_msg", "message", "msg"):
            text = _safe_upstream_text(root.get(key))
            if text:
                return text
    return ""


def _error_code(payload: dict[str, Any]) -> str:
    for root in (payload, *(_ for _ in _nested_dicts(payload)[1:])):
        code = root.get("error_code") or root.get("code") or root.get("status_code")
        if code not in (None, ""):
            return str(code)
    return ""


def classify_status(status: int, body: str) -> None:
    parsed: dict[str, Any] | None = None
    try:
        value = json.loads(body)
        if isinstance(value, dict):
            parsed = value
    except (json.JSONDecodeError, TypeError):
        parsed = None
    if parsed is None and body and "shark_admin" in body and "verify" in body:
        match = re.search(r'"(?:error_code|code)"\s*:\s*"?(\d+)"?', body)
        code = match.group(1) if match else str(status)
        scene_match = re.search(r'"verify_scene"\s*:\s*"([^"]+)"', body)
        decision = {"type": "verify", "from": "shark_admin",
                    "verify_scene": scene_match.group(1) if scene_match else ""}
        raise _challenge_from_decision(code, decision, {})
    safe_detail = _safe_upstream_text(parsed and _upstream_message(parsed), 200)
    if parsed is not None:
        decision = _verify_decision(parsed)
        code = _error_code(parsed) or str(status)
        if decision is not None:
            raise _challenge_from_decision(code, decision, parsed)
        if code == "710012001":
            raise UpstreamAuthError(
                f"Doubao session was revoked ({code}).", code=code
            )
        if status == 401:
            raise UpstreamAuthError(
                f"Doubao login is invalid or expired ({code}).", code=code
            )
        if status in {403, 412}:
            raise UpstreamChallengeError(
                f"豆包要求账号完成人工验证（code={code}, HTTP {status}）。"
                "请在网关所用同一身份/官方客户端完成验证后再试。",
                code=code,
                log_id=_safe_upstream_text(parsed.get("log_id") or parsed.get("logid"), 64),
            )
        if status == 429:
            code = code if code != "429" else "429"
            raise UpstreamRateLimitError(
                f"Doubao rate limit reached ({code}).", code=code
            )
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
        raise UpstreamRateLimitError("Doubao rate limit reached.", code="429")
    if status >= 500:
        suffix = f": {safe_detail}" if safe_detail else ""
        raise UpstreamError(
            f"Doubao upstream returned HTTP {status}{suffix}.",
            code=str(status),
            upstream_message=safe_detail,
        )
    if status >= 400:
        detail = safe_detail or _safe_upstream_text(body[:500], 200) or "no response body"
        raise UpstreamError(
            f"Doubao upstream returned HTTP {status}: {detail}",
            code=str(status),
            upstream_message=detail,
        )


def classify_body_error(payload: dict[str, Any]) -> None:
    code = _error_code(payload)
    event = str(payload.get("_event") or "")
    upstream_message = _upstream_message(payload)
    replay = _as_flag(_flag(payload, "is_replay")) is True
    is_retryable = _as_flag(_flag(payload, "is_retryable"))
    log_id = _safe_upstream_text(_flag(payload, "log_id") or _flag(payload, "logid"), 64)

    # Risk-control verify is authoritative regardless of the wrapper code,
    # including code=0/STREAM_ERROR frames and 710020702.
    decision = _verify_decision(payload)
    if decision is not None:
        raise _challenge_from_decision(
            code or ("STREAM_ERROR" if event else "upstream_challenge"),
            decision,
            payload,
        )

    if code in {"0", "200", ""}:
        if event == "STREAM_ERROR":
            if replay:
                detail = f"：{upstream_message}" if upstream_message else ""
                raise UpstreamReplayError(
                    f"Doubao 判定请求为重放（710020702 system error{detail}）。",
                    code="upstream_replay",
                    upstream_message=upstream_message,
                )
            detail = f"：{upstream_message}" if upstream_message else ""
            raise UpstreamError(
                f"Doubao reported a stream error{detail}",
                code="upstream_stream_error",
                upstream_message=upstream_message,
                is_retryable=is_retryable,
                log_id=log_id,
            )
        return
    if code in {"710012001"}:
        detail = f"：{upstream_message}" if upstream_message else ""
        raise UpstreamAuthError(
            f"Doubao session was revoked ({code}{detail}); import a fresh account.",
            code=code,
        )
    if code in {"710022002"}:
        # "当前服务访问频繁" — a frequency block: wait and retry later rather
        # than demanding a human captcha.
        detail = f"：{upstream_message}" if upstream_message else ""
        raise UpstreamRateLimitError(
            f"Doubao account is rate limited ({code}{detail}).", code=code
        )
    if code in {"710022004"}:
        detail = f"：{upstream_message}" if upstream_message else ""
        raise UpstreamChallengeError(
            f"豆包要求账号完成人工验证（code={code}{detail}）。"
            "请在网关所用同一身份/官方客户端完成验证后再试。",
            code=code,
            log_id=log_id,
        )
    if code in {"710022005", "710022006"}:
        detail = f"：{upstream_message}" if upstream_message else ""
        raise UpstreamRateLimitError(
            f"Doubao account is rate limited ({code}{detail}).", code=code
        )
    if code in {"710010702"}:
        # Work-task runtime unavailable (e.g. missing local tool_local queue),
        # NOT an account identity challenge. Do not mark the account as
        # requiring human verification.
        detail = f"：{upstream_message}" if upstream_message else ""
        raise UpstreamError(
            f"Doubao work-task runtime unavailable ({code}{detail}).",
            code=code,
            upstream_message=upstream_message,
            is_retryable=is_retryable,
            log_id=log_id,
        )
    if code == "710020702" and replay:
        detail = f"：{upstream_message}" if upstream_message else ""
        raise UpstreamReplayError(
            f"Doubao 判定请求为重放（710020702 system error{detail}）。",
            code="upstream_replay",
            upstream_message=upstream_message,
        )
    if upstream_message:
        suffix = f" {upstream_message}"
    else:
        suffix = " upstream stream error" if event == "STREAM_ERROR" else ""
    flags = []
    if replay:
        flags.append("is_replay")
    if is_retryable is False:
        flags.append("non_retryable")
    if log_id:
        flags.append(f"log_id={log_id}")
    suffix += f" [{', '.join(flags)}]" if flags else ""
    raise UpstreamError(
        f"Doubao error {code}:{suffix}" if suffix else f"Doubao error {code}",
        code=code,
        upstream_message=upstream_message,
        is_replay=replay,
        is_retryable=is_retryable,
        log_id=log_id,
    )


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
        self.on_cookies_rotated: Callable[[Account], Awaitable[None]] | None = None

    def _create_client(self, account: Account) -> httpx.AsyncClient:
        options: dict[str, Any] = {
            # HTTP/1.1 can batch this upstream's SSE headers, events and final
            # marker for tens of seconds. Prefer HTTP/2 via ALPN; httpx still
            # negotiates HTTP/1.1 when the server does not support HTTP/2.
            "http2": True,
            "timeout": httpx.Timeout(
                self.settings.request_timeout_seconds, connect=20
            ),
            "follow_redirects": False,
            "cookies": account.cookies,
        }
        if self.settings.proxy:
            options["proxy"] = self.settings.proxy
        return httpx.AsyncClient(**options)

    def _revision(self, account: Account) -> str:
        # Hash the imported credentials, not the client's cookie jar: responses
        # may refresh cookies, while an import must discard the old jar/pool.
        return hashlib.sha256(json.dumps(
            [account.cookies, account.device_id, account.web_id, account.device_name,
             account.app_id, account.client_profile, account.client_version, account.fingerprint, account.user_agent,
             repr(self.settings)],
            sort_keys=True,
        ).encode("utf-8")).hexdigest()

    async def _client_for(self, account: Account) -> httpx.AsyncClient:
        revision = self._revision(account)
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
            try:
                await self._sync_cookies(account)
            except Exception:  # cookie sync must never mask the real result
                logger.warning("Could not persist rotated Doubao cookies", exc_info=True)
            lock.release()

    async def _sync_cookies(self, account: Account) -> None:
        """Write Set-Cookie rotations from the live client jar back to account.

        v1.4.0 claimed rotations were kept, but the jar lived only in memory and
        was discarded whenever the client was rebuilt/reloaded. Persisting the
        rotated cookies keeps the next turn aligned with the official session.
        """
        async with self._clients_lock:
            cached = self._clients.get(account.id)
            if cached is None:
                return
            cookies = getattr(cached[1], "cookies", None)
            jar = getattr(cookies, "jar", None)
            if jar is None:
                return
            merged = dict(account.cookies)
            changed = False
            try:
                items = list(jar)
            except TypeError:
                return
            for cookie in items:
                name = getattr(cookie, "name", "")
                value = getattr(cookie, "value", None)
                if name and value is not None and merged.get(name) != value:
                    merged[name] = str(value)
                    changed = True
            if not changed:
                return
            account.cookies = merged
            # A response rotation must not rebuild the client next turn (the
            # jar already holds the rotated cookies). An explicit import still
            # changes account.cookies outside this method and invalidates the
            # cached revision, discarding the old jar/pool as intended.
            self._clients[account.id] = (self._revision(account), cached[1])
            callback = self.on_cookies_rotated
        if callback is not None:
            await callback(account)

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
                if isinstance(parsed, str):
                    try:
                        inner = json.loads(parsed)
                    except json.JSONDecodeError:
                        inner = None
                    if isinstance(inner, dict):
                        parsed = inner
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
