from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
import uuid
import weakref
from collections.abc import AsyncIterator
from contextlib import aclosing, suppress
from pathlib import Path
from typing import Any

from .accounts import Account, AccountPool
from .catalog import DEFAULT_MODEL_ID, REASONING_LEVELS, request_model
from .affinity import AccountAffinity
from .errors import (
    AccountBusyError,
    NoAvailableAccountError,
    UpstreamAuthError,
    UpstreamChallengeError,
    UpstreamError,
    UpstreamRateLimitError,
)
from .logs import RequestLog, RequestLogEntry
from .models import ChatCompletionRequest
from .models import ChatMessage
from .usage import official_usage
from .native_sessions import NativeSessions
from .routing import RoutingPolicy
from .protocol import (
    chunk_payload,
    completion_id,
    completion_payload,
    UpstreamTextParser,
    sse_data,
    upstream_payload,
    validate_request,
    resolve_reasoning_effort,
    rotate_payload_ids,
)
from .transport import DirectTransport
from .tool_bridge import ToolEnvelopeStreamGate, parse_tool_response, unstreamed_remainder
from .image_inputs import load_image, ImageInput
from .image_upload import upload_image, ImageUploadError
from .request_contract import enforce_contract, validate_tool_arguments, estimate_tokens, get_output_limit
from .output_budget import OutputBudget

# Backoff schedule for a bare 710022004 (risk-control verify) resend. Only one
# resend is allowed (see the `attempt >= 1` guard below): the first hit may be a
# false positive, a second one confirms the flag and is surfaced as 429 /
# needs_verification. The tuple's length also gates unrelated retry loops, so it
# stays three slots on purpose.
CHALLENGE_RETRY_DELAYS = (0.8, 1.5, 3.0)

logger = logging.getLogger(__name__)


class ChatService:
    def __init__(
        self,
        pool: AccountPool,
        transport: DirectTransport,
        *,
        model_key: str,
        app_id: str,
        workspace_root: Path,
        default_model: str = DEFAULT_MODEL_ID,
        request_log: RequestLog | None = None,
    ) -> None:
        self.pool = pool
        self.transport = transport
        self.transport.on_cookies_rotated = self._persist_cookie_rotation
        self.model_key = model_key
        self.app_id = app_id
        self.workspace_root = workspace_root
        self.default_model = default_model
        self.request_log = request_log
        self.catalog = None
        self.affinity = AccountAffinity()
        self.native_sessions = NativeSessions()
        self.routing = RoutingPolicy()
        # Upstream 710020702 ("system error") has been observed when trying to
        # continue a native Doubao conversation.  Remember the affected model
        # for a while and stop attempting native continuation for it.
        self._native_reuse_blocked_until: dict[str, float] = {}
        # Serialize turns of the same logical conversation across account
        # selection, native-session reservation and challenge retries. Without
        # this, two overlapping turns both see no reusable native session and
        # create two upstream conversations.
        self._conversation_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    async def _persist_cookie_rotation(self, account: Account) -> None:
        try:
            await self.pool.persist_account(account)
        except Exception:
            logger.warning("Could not save rotated cookies for account %s", account.id, exc_info=True)

    def _native_reuse_allowed(self, model: str) -> bool:
        expires = self._native_reuse_blocked_until.get(model, 0.0)
        if expires and expires <= time.monotonic():
            self._native_reuse_blocked_until.pop(model, None)
            return True
        return not expires

    def _suspend_native_reuse(self, model: str) -> None:
        self._native_reuse_blocked_until[model] = time.monotonic() + 1800

    def _conversation_lock(self, key: str) -> asyncio.Lock:
        # Active owners and waiters keep strong references; idle locks disappear
        # automatically without racing a waiter during dictionary cleanup.
        return self._conversation_locks.setdefault(key, asyncio.Lock())

    def prepare(self, request):
        if self.catalog is not None:
            request = self.catalog.bind(request)
        return validate_request(request)

    async def probe(
        self, request: ChatCompletionRequest, *, account_id: str,
    ) -> dict[str, Any]:
        """Verify one account from its first answer text, then close the stream."""
        request = self.prepare(request)
        request._probe_mode = True
        target = self.pool.find(account_id)
        if (
            target is not None
            and target.enabled
            and target.failure_type == 'needs_verification'
            and target.cooldown_until > time.time()
        ):
            wait = max(1, int(target.cooldown_until - time.time() + 0.999))
            raise UpstreamChallengeError(
                f"账号仍在人工验证冷却中（剩余约 {wait} 秒），本次测试未发送请求。"
                "请先在网关所用同一身份的官方客户端完成验证并更新 Cookie，"
                "或等待冷却结束后再测试。",
                code=target.error_code or "upstream_challenge",
                retry_after=wait,
            )
        # Once the cooldown has elapsed (or the operator explicitly cleared
        # it), a manual probe is allowed as the single recovery attempt.  An
        # account whose error_code marks verification but whose cooldown has
        # not started (cooldown_until == 0) is probed through the targeted
        # verification path and restored by mark_success on the first content.
        recovery = bool(target and target.enabled and target.failure_type == 'needs_verification')
        if recovery:
            request._verification_probe_id = account_id
        entry = self._start_log(request, "admin-account-test")
        started_at = time.time()
        received = False
        try:
            async with aclosing(self._fragments_with_retry(request, entry, {account_id})) as fragments:
                async for kind, text in fragments:
                    if kind != "content" or not text.strip():
                        continue
                    received = True
                    if recovery:
                        continue
                    account = self.pool.find(account_id)
                    if account is not None:
                        self.pool.mark_success(account, started_at=started_at)
                    self._log_success(entry)
                    return {"model": request.normalized_model, "verified": "first_content"}
            if received and recovery:
                self._log_success(entry)
                return {'model':request.normalized_model,'verified':'complete_recovery'}
            raise UpstreamError("Doubao returned no answer text.", code="empty_response")
        except Exception as exc:
            self._log_failure(entry, str(exc))
            raise
        finally:
            self._log_interrupted(entry)

    async def complete(
        self, request: ChatCompletionRequest, *,
        allowed_ids: set[str] | None = None, key_id: str = "",
    ) -> dict[str, Any]:
        request._affinity_scope = key_id
        request = self.prepare(request)
        log_entry = self._start_log(request, key_id)
        content: list[str] = []
        reasoning: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        finish_reason = "stop"
        converted = self._converted_fragments(request, log_entry, allowed_ids)
        try:
            async for kind, text in converted:
                if kind == "ready":
                    continue
                if kind == "content":
                    content.append(text)
                elif kind == "tool_calls":
                    tool_calls.extend(text)
                elif kind == "finish":
                    finish_reason = text
                else:
                    reasoning.append(text)
            answer = "".join(content)
            if not answer and not tool_calls and finish_reason != "length":
                raise UpstreamError("Doubao returned an empty response.", code="empty_response")
            output_text = answer + "".join(reasoning)
            if tool_calls:
                output_text += json.dumps([call["function"] for call in tool_calls], ensure_ascii=False)
            from .context import estimate_request_tokens
            result = completion_payload(
                request_id=completion_id(),
                model=request.normalized_model,
                content=answer,
                reasoning="".join(reasoning),
                prompt_tokens=estimate_request_tokens(request),
                completion_tokens=estimate_tokens(output_text),
            )
            result["choices"][0]["finish_reason"] = finish_reason
            result["usage"]["is_estimated"] = True
            if request._official_usage:
                result['usage'] = request._official_usage
            result["gateway_context"] = getattr(request, "gateway_context", {})
            result['gateway_context']['native_session_reused'] = request._native_reused
            if tool_calls:
                result["choices"][0]["message"]["content"] = answer or None
                result["choices"][0]["message"]["tool_calls"] = tool_calls
                result["choices"][0]["finish_reason"] = "tool_calls"
            self._log_usage(log_entry, request, output_text, "".join(reasoning))
            self._log_success(log_entry)
            return result
        except Exception as exc:
            self._log_failure(log_entry, str(exc))
            raise
        finally:
            await converted.aclose()
            self._log_interrupted(log_entry)

    async def stream(
        self, request: ChatCompletionRequest, *,
        allowed_ids: set[str] | None = None, key_id: str = "",
    ) -> AsyncIterator[str]:
        request._affinity_scope = key_id
        request = self.prepare(request)
        log_entry = self._start_log(request, key_id)
        request_id = completion_id()
        has_tools = False
        finish_reason = "stop"
        visible_output: list[str] = []
        reasoning_output: list[str] = []
        converted = self._converted_fragments(request, log_entry, allowed_ids)
        role_sent = False
        try:
            async for kind, text in converted:
                if kind == "ready":
                    # Upstream ACK/heartbeat is not user-visible data.  Do not
                    # commit HTTP 200 or emit a role chunk until real content,
                    # reasoning or a tool call exists: otherwise a following
                    # 710020702/stream error becomes "200 + empty completion",
                    # which agent clients treat as a successful empty answer.
                    continue
                if kind == "finish":
                    finish_reason = text
                    continue
                if not text:
                    continue
                if not role_sent:
                    # Emit the role chunk only together with the first visible
                    # payload so pre-stream failures surface as a real HTTP
                    # error status instead of 200 + in-band error.
                    role_sent = True
                    yield sse_data(chunk_payload(
                        request_id=request_id,
                        model=request.normalized_model,
                        role="assistant",
                    ))
                if kind == "tool_calls":
                    has_tools = True
                    visible_output.append(json.dumps([call["function"] for call in text], ensure_ascii=False))
                    chunk = chunk_payload(request_id=request_id, model=request.normalized_model)
                    chunk["choices"][0]["delta"] = {
                        "tool_calls": [dict(call, index=index) for index, call in enumerate(text)]
                    }
                    yield sse_data(chunk)
                    continue
                visible_output.append(text)
                if kind == "reasoning":
                    reasoning_output.append(text)
                field = "content" if kind == "content" else "reasoning"
                yield sse_data(
                    chunk_payload(
                        request_id=request_id,
                        model=request.normalized_model,
                        **{field: text},
                    )
                )
            if not role_sent:
                raise UpstreamError(
                    "Doubao returned an empty response.", code="empty_response"
                )
            # Finish bookkeeping before Yielding the terminal chunk. A client
            # may stop reading as soon as it sees finish_reason (without pulling
            # [DONE]); logging after the yield would then mark a fully streamed
            # answer as "request ended before completion".
            self._log_usage(log_entry, request, "".join(visible_output), "".join(reasoning_output))
            self._log_success(log_entry)
            yield sse_data(
                chunk_payload(
                    request_id=request_id,
                    model=request.normalized_model,
                    finish_reason="tool_calls" if has_tools else finish_reason,
                )
            )
            if request.stream_options and request.stream_options.get("include_usage"):
                from .context import estimate_request_tokens
                prompt_count = estimate_request_tokens(request)
                completion_count = estimate_tokens("".join(visible_output))
                yield sse_data({
                    "id": request_id, "object": "chat.completion.chunk", "model": request.normalized_model,
                    "created": int(time.time()), "choices": [],
                    "usage": request._official_usage or {"prompt_tokens": prompt_count, "completion_tokens": completion_count, "total_tokens": prompt_count + completion_count, "is_estimated": True},
                })
            yield "data: [DONE]\n\n"
        except Exception as exc:
            self._log_failure(log_entry, str(exc))
            raise
        finally:
            await converted.aclose()
            self._log_interrupted(log_entry)

    async def _converted_fragments(
        self,
        request: ChatCompletionRequest,
        log_entry: RequestLogEntry | None,
        allowed_ids: set[str] | None,
    ) -> AsyncIterator[tuple[str, Any]]:
        """Use one response conversion path for JSON and SSE clients.

        Ordinary text streams incrementally. Tool-enabled requests stream the
        prose part immediately and only hold back text that may begin a
        tool-call envelope, so envelopes can still be validated as a whole.
        """
        tools = getattr(request, "tools", None)
        tool_choice = getattr(request, "tool_choice", None)
        bridge_enabled = bool(tools) and tool_choice != "none"
        structured = bridge_enabled or bool(request.response_format and request.response_format.get("type") != "text")
        budget = OutputBudget(request)
        buffered: list[str] = []
        raw_parts: list[str] = []
        emitted_parts: list[str] = []
        plain_parts: list[str] = []
        gate = ToolEnvelopeStreamGate() if bridge_enabled else None
        has_answer = False
        calls: list[dict[str, Any]] = []
        content: str | None = None
        async with aclosing(self._fragments_with_retry(request, log_entry, allowed_ids)) as fragments:
            async for kind, text in fragments:
                if kind == "ready":
                    # Internal preflight marker: let the HTTP/SSE layer emit
                    # its role frame and heartbeat before a structured response
                    # has enough text to validate or parse.
                    yield kind, text
                    continue
                if kind == "content" and text:
                    has_answer = True
                if bridge_enabled:
                    if kind == "content":
                        raw_parts.append(text)
                        safe = gate.feed(text)
                        if safe:
                            emitted_parts.append(safe)
                            visible = budget.feed(kind, safe)
                            if visible:
                                yield kind, visible
                            if budget.finished:
                                yield "finish", budget.finish_reason
                                return
                    else:
                        visible = budget.feed(kind, text)
                        if visible:
                            yield kind, visible
                        if budget.finished:
                            yield "finish", budget.finish_reason
                            return
                    continue
                if structured and kind == "content":
                    buffered.append(text)
                else:
                    visible = budget.feed(kind, text)
                    if visible:
                        if kind == "content":
                            plain_parts.append(visible)
                        yield kind, visible
                    if budget.finished:
                        yield "finish", budget.finish_reason
                        return
        if bridge_enabled:
            raw = "".join(raw_parts)
            content, calls = parse_tool_response(raw, tools, tool_choice, request.parallel_tool_calls)
            validate_tool_arguments(calls, tools)
            if not calls:
                content = enforce_contract(content or "", request)
            emitted = "".join(emitted_parts)
            text_out = content or ""
            residual = unstreamed_remainder(emitted, text_out)
            if residual:
                visible = budget.feed("content", residual) + budget.flush()
                if visible:
                    if request.response_format and budget.finish_reason != "length":
                        visible = enforce_contract(visible, request)
                    yield "content", visible
            if calls:
                call_text = json.dumps([call["function"] for call in calls], ensure_ascii=False)
                if budget.remaining is not None and estimate_tokens(call_text) > budget.remaining:
                    yield "finish", "length"
                    return
                if not budget.finished:
                    yield "tool_calls", calls
            has_answer = bool(text_out or calls)
        elif structured:
            raw = "".join(buffered)
            content = enforce_contract(raw or "", request)
            if content:
                visible = budget.feed("content", content) + budget.flush()
                if visible:
                    if request.response_format and budget.finish_reason != "length":
                        visible = enforce_contract(visible, request)
                    yield "content", visible
            has_answer = bool(content)
        else:
            tail = budget.flush()
            if tail:
                plain_parts.append(tail)
                yield "content", tail
        if not has_answer:
            raise UpstreamError("Doubao returned an empty response.", code="empty_response")
        if bridge_enabled:
            self._remember_native(request, content, calls)
        elif structured:
            self._remember_native(request, content, [])
        else:
            self._remember_native(request, "".join(plain_parts), [])
        yield "finish", "tool_calls" if calls and not budget.finished else budget.finish_reason

    def _remember_native(self, request, content, calls):
        """Record the native conversation once the response is validated."""
        state = getattr(request, '_native_save', None)
        if not state:
            return
        added = []
        if content:
            added.append(ChatMessage(role='assistant', content=content))
        if calls:
            normalized = [
                {
                    'id': call.get('id'),
                    'type': 'function',
                    'function': {
                        'name': call['function']['name'],
                        'arguments': call['function']['arguments'],
                    },
                }
                for call in calls
            ]
            added.append(ChatMessage(role='assistant', content=None, tool_calls=normalized))
        if not added:
            # Reasoning-only / empty-prose turns can still be reused: the
            # stored prefix is just the conversation up to this turn.
            self.native_sessions.save(
                state['key'], state['account'], state['signature'],
                state['messages'],
                state['conversation_id'], state['section_id'],
            )
            return
        self.native_sessions.save(
            state['key'], state['account'], state['signature'],
            state['messages'] + added,
            state['conversation_id'], state['section_id'],
        )

    async def _fragments_with_retry(
        self,
        request: ChatCompletionRequest,
        log_entry: RequestLogEntry | None,
        allowed_ids: set[str] | None = None,
    ) -> AsyncIterator[tuple[str, str]]:
        affinity_key = self.affinity.key(request)
        if not affinity_key:
            async with aclosing(self._fragments_with_retry_inner(
                request, log_entry, allowed_ids, affinity_key,
            )) as fragments:
                async for fragment in fragments:
                    yield fragment
            return
        lock = self._conversation_lock(affinity_key)
        settings = getattr(self.transport, 'settings', None)
        wait_timeout = max(1.0, float(getattr(settings, 'queue_wait_seconds', 60.0)))
        try:
            await asyncio.wait_for(lock.acquire(), timeout=wait_timeout)
        except asyncio.TimeoutError:
            raise AccountBusyError(
                "This conversation still has a request in flight; retry shortly.",
                code="conversation_busy",
                retry_after=10,
            ) from None
        try:
            async with aclosing(self._fragments_with_retry_inner(
                request, log_entry, allowed_ids, affinity_key,
            )) as fragments:
                async for fragment in fragments:
                    yield fragment
        finally:
            lock.release()

    async def _fragments_with_retry_inner(
        self,
        request: ChatCompletionRequest,
        log_entry: RequestLogEntry | None,
        allowed_ids: set[str] | None,
        affinity_key: str,
    ) -> AsyncIterator[tuple[str, str]]:
        sources = [
            part["image_url"]["url"] for message in request.messages if isinstance(message.content, list)
            for part in message.content if part.get("type") == "image_url"
        ]
        if sources and not any(account.available and (allowed_ids is None or account.id in allowed_ids) for account in self.pool.accounts):
            raise NoAvailableAccountError("No usable Doubao account.")
        images: list[ImageInput] = []
        total_bytes = 0
        for source in sources:
            image = await load_image(source)
            total_bytes += len(image.data)
            if total_bytes > 20 * 1024 * 1024:
                from .protocol import UnsupportedContentError
                raise UnsupportedContentError("Total image data exceeds the 20 MiB request limit.")
            images.append(image)
        attempted: set[str] = set()
        if self.catalog is not None and self.pool.accounts:
            catalog_ids = self.catalog.eligible_ids(request.normalized_model, {account.id for account in self.pool.accounts})
            if catalog_ids is not None:
                allowed_ids = catalog_ids if allowed_ids is None else allowed_ids & catalog_ids
                if not allowed_ids:
                    raise NoAvailableAccountError('当前允许的账号尚未在官方目录中开通此模型，请刷新目录或使用有权限的账号。', code='model_no_available_account')
        last_error: Exception | None = None
        large = self.routing.is_large(request)
        if large:
            eligible = {account.id for account in self.pool.accounts if not self.routing.blocked(account.id)}
            allowed_ids = eligible if allowed_ids is None else allowed_ids & eligible
            if not allowed_ids:
                from .errors import AccountBusyError
                raise AccountBusyError('大请求预算暂时用尽，请稍后重试或调整转发策略。', code='large_request_budget')
        for _ in range(max(1, len(self.pool.accounts))):
            try:
                account = await self.pool.acquire(
                    allowed_ids=allowed_ids,
                    preferred_id=self.affinity.get(affinity_key),
                    verification_id=request._verification_probe_id or None,
                    exclude_ids=attempted,
                )
            except NoAvailableAccountError:
                if last_error:
                    raise last_error
                raise
            if account.id in attempted:
                await self.pool.release(account)
                break
            if large and self.routing.blocked(account.id):
                await self.pool.release(account)
                allowed_ids.discard(account.id)
                continue
            attempted.add(account.id)
            if large:
                self.routing.admit(account.id)
            request._official_usage = None
            if self.request_log is not None and log_entry is not None:
                self.request_log.account(log_entry, account.id)
            emitted = False
            started_at = time.time()
            try:
                async with aclosing(self._fragments(account, request, images)) as fragments:
                    async for fragment in fragments:
                        # Readiness proves the upstream accepted the stream but
                        # is not user-visible output; a following 710022004 may
                        # still be retried safely.
                        if fragment[0] != 'ready' and fragment[1]:
                            emitted = True
                        if log_entry is not None and not log_entry.first_token_at and fragment[0] in {"content", "reasoning"} and fragment[1]:
                            log_entry.first_token_at = time.time()
                        yield fragment
                if not emitted:
                    raise UpstreamError(
                        "Doubao returned an empty response.", code="empty_response"
                    )
                self.pool.mark_success(account, started_at=started_at)
                self.affinity.bind(affinity_key, account.id)
                return
            except UpstreamAuthError as exc:
                self.affinity.forget(affinity_key)
                if emitted or request._had_partial_output:
                    raise
                account.last_error = exc.message
                account.error_code = exc.code
                account.last_error_at = time.time()
                try:
                    await self.pool.set_enabled(account.id, False)
                except Exception:
                    account.enabled = False
                    account.last_error = exc.message
                last_error = exc
            except UpstreamChallengeError as exc:
                self.affinity.forget(affinity_key)
                if emitted or request._had_partial_output:
                    raise
                account.last_error = exc.message
                account.error_code = exc.code
                account.last_error_at = time.time()
                try:
                    # Pause for the challenge cooldown instead of locking the
                    # account until a human intervenes; after the cooldown the
                    # next real request probes upstream once.
                    self.pool.mark_challenge(account, exc.message, exc.code)
                except Exception:
                    account.last_error = exc.message
                remaining = max(1, int(account.cooldown_until - time.time() + 0.999))
                exc.retry_after = remaining
                # Never resend the same prompt from another account: a flagged
                # account gets new conversations refused, and fanning out only
                # spreads the flag across the pool.
                raise
            except UpstreamRateLimitError as exc:
                self.affinity.forget(affinity_key)
                if emitted or request._had_partial_output:
                    raise
                # 710022002 is a frequency block: wait longer than the generic
                # cooldown before retrying.
                seconds = max(self.pool.cooldown_seconds, 180) if exc.code == '710022002' else None
                self.pool.mark_cooldown(account, exc.message, error_code=exc.code, seconds=seconds)
                last_error = exc
            except ImageUploadError:
                # A storage upload failure does not invalidate this account and
                # must not fan out the same private images across the pool.
                raise
            except (UpstreamError, OSError) as exc:
                self.affinity.forget(affinity_key)
                if emitted or request._had_partial_output:
                    raise
                code = getattr(exc, "code", "network_error")
                # Timeouts, truncated streams and transient decoding/network
                # failures are request-scoped, not account bans. Parking the
                # only account for 60 seconds turned a retryable interruption
                # into a wave of 429s and made Hermes/DSH abandon the task.
                transient = {
                    'upstream_timeout', 'upstream_incomplete_reply',
                    'empty_response', 'invalid_upstream_event',
                    'invalid_upstream_snapshot', 'invalid_upstream_metadata',
                    'upstream_frame_too_large', 'stream_error',
                    'upstream_stream_error', 'network_error',
                    '710020702', 'upstream_replay',
                }
                seconds = 0 if code in transient or isinstance(exc, OSError) else min(5, self.pool.cooldown_seconds)
                self.pool.mark_cooldown(account, str(exc), error_code=code, seconds=seconds)
                last_error = exc
            finally:
                await self.pool.release(account)
        if last_error:
            raise last_error
        raise NoAvailableAccountError("No usable Doubao account.")

    async def _events_with_fallback_poll(
        self, events: AsyncIterator[dict[str, Any]], parser: UpstreamTextParser,
    ) -> AsyncIterator[dict[str, Any] | None]:
        """Yield upstream events and wake periodically for fallback grace.

        ``None`` is a poll tick, not an upstream event. The pending ``anext``
        task is kept alive across timeouts, so polling never cancels or closes
        the upstream stream.
        """
        async with aclosing(events):
            iterator = events.__aiter__()
            pending: asyncio.Future | None = None
            try:
                while True:
                    if pending is None:
                        pending = asyncio.ensure_future(anext(iterator))
                    if parser.fallback_grace_pending():
                        done, _ = await asyncio.wait({pending}, timeout=0.2)
                        if not done:
                            yield None
                            continue
                    try:
                        if pending.done():
                            event = pending.result()
                        else:
                            event = await pending
                    except StopAsyncIteration:
                        pending = None
                        break
                    pending = None
                    yield event
            finally:
                if pending is not None:
                    if not pending.done():
                        pending.cancel()
                    with suppress(BaseException):
                        await pending

    async def _fragments(
        self, account: Account, request: ChatCompletionRequest,
        images: list[ImageInput] | None = None,
    ) -> AsyncIterator[tuple[str, str]]:
        # Each request has its own uploads, workspace, IDs and parser. The pool
        # reserves capacity; a whole-request account lock would ignore that cap.
        uploaded = [
            await upload_image(self.transport, account, image, filename=f"image-{index}.{image.filename.rsplit('.', 1)[-1]}")
            for index, image in enumerate(images or [], 1)
        ]
        # One canonical desktop work-surface payload for every account.  The
        # old web/desktop branching caused work-model requests to be sent in a
        # web-only shape (710020702) whenever normalization had rewritten the
        # account profile.
        payload = upstream_payload(
            request,
            model_key=request_model(request).upstream_key,
            images=uploaded,
        )
        if self.catalog is not None and account.id in self.catalog.bot_ids:
            payload['client_meta']['bot_id'] = self.catalog.bot_ids[account.id]
        affinity_key = self.affinity.key(request)
        signature = json.dumps([request.normalized_model,resolve_reasoning_effort(request),
            request.response_format,getattr(request,'verbosity',None),request.stop,
            request.max_tokens,request.max_completion_tokens,
            getattr(request,'tools',None),getattr(request,'tool_choice',None),
            getattr(request,'parallel_tool_calls',None)],sort_keys=True,default=str)
        # Tool-calling turns must always create a fresh Doubao conversation.
        # Sending only the tool-result tail into an existing native chat was
        # followed by upstream 710020702 (system error) after ~35s and broke
        # every agent retry.  Plain-text native reuse remains an opt-in
        # experiment (off by default) and is suspended for 30 minutes for a
        # model as soon as upstream reports 710020702 on a reused branch.
        has_tools = bool(getattr(request, 'tools', None))
        eligible = (
            bool(self.routing.config['native_sessions'])
            and not images
            and not has_tools
            and not request._probe_mode
            and self._native_reuse_allowed(request.normalized_model)
        )
        entry, reserved = self.native_sessions.reserve(affinity_key,account,request,signature) if eligible else (None,False)
        fresh_payload = copy.deepcopy(payload)
        reserved_branch = entry.get('conversation_id', '') if entry else ''
        if eligible:
            request._native_save = None
        request._native_reused = bool(entry)
        if entry:
            from .protocol import render_prompt
            tail = request.messages[entry['count']:]
            payload['messages'][0]['content_block'][0]['content']['text_block']['text'] = render_prompt(tail)
            rotate_payload_ids(
                payload,
                conversation_id=entry['conversation_id'],
                section_id=entry['section_id'],
                continue_conversation=True,
            )
        complete = False
        emitted = False
        drop_reserved_branch = False
        midstream_retries = 0
        try:
            # Retry 710022004 before any model text with the exact same upstream
            # payload.  A reused native branch answered with 710020702 before
            # visible output is dropped and retried once as a fresh chat; a
            # fresh chat that fails the same way gets one fresh retry too.
            # Never cool the account for 710020702: it is a stream/system
            # failure, not an account ban.
            for attempt, delay in enumerate((0.0, *CHALLENGE_RETRY_DELAYS)):
                if delay:
                    await asyncio.sleep(delay)
                parser = UpstreamTextParser(defer_fallback=not request._probe_mode)
                conversation_id = entry['conversation_id'] if entry else ''
                section_id = entry['section_id'] if entry else ''
                request._official_usage = None
                first_event = True
                try:
                    async with aclosing(self._events_with_fallback_poll(
                        self.transport.stream(account, payload), parser,
                    )) as events:
                        async for event in events:
                            if event is None:
                                for kind, text in parser.poll_fallback():
                                    if text:
                                        emitted = True
                                        yield kind, text
                                continue
                            if first_event:
                                first_event = False
                                # DirectTransport classifies an initial
                                # STREAM_ERROR before yielding it. Reaching this
                                # point is therefore a useful preflight signal
                                # for the HTTP layer, even before visible text.
                                yield 'ready', ''
                            billing = official_usage(event)
                            if billing:
                                request._official_usage = billing
                            ack = event.get('ack_client_meta')
                            if isinstance(ack,dict):
                                conversation_id = ack.get('conversation_id') or conversation_id
                                section_id = ack.get('section_id') or section_id
                            if event.get('_event') == 'SSE_REPLY_END' and event.get('end_type') in {1, 2, 3, '1', '2', '3'}:
                                complete = True
                            for kind, text in parser.feed(event):
                                if text:
                                    emitted = True
                                    yield kind, text
                            for kind, text in parser.poll_fallback():
                                if text:
                                    emitted = True
                                    yield kind, text
                            if parser.has_content():
                                # Buffered fallback still proves upstream
                                # produced answer text; never retry a
                                # challenge/error after partial generation.
                                emitted = True
                            output_limit = get_output_limit(request)
                            if (
                                output_limit is not None
                                and parser.buffered_content_length() >= output_limit
                            ):
                                # The request has a small explicit output cap.
                                # Commit fallback as soon as the cap is covered
                                # so the upper layer can close upstream early.
                                for kind, text in parser.flush_fallback():
                                    if text:
                                        emitted = True
                                        yield kind, text
                    # Flush buffered fallback channels only after the stream has
                    # ended. When tts_content existed, finish() is a no-op; when
                    # it never appeared, this emits the best complete candidate
                    # once instead of leaking an incomplete early slice.
                    for kind, text in parser.finish():
                        if text:
                            emitted = True
                            yield kind, text
                    if reserved and complete and conversation_id:
                        # Save only after response conversion succeeds; the
                        # upper layer knows client-visible text and tool calls.
                        request._native_save = {
                            'key': affinity_key, 'account': account, 'signature': signature,
                            'messages': list(request.messages), 'conversation_id': conversation_id,
                            'section_id': section_id,
                        }
                    break
                except UpstreamChallengeError as exc:
                    # Flush any buffered fallback text before surfacing an
                    # error so a partial answer is not silently lost.
                    for kind, text in parser.flush_fallback():
                        if text:
                            emitted = True
                            yield kind, text
                    if parser.has_content():
                        request._had_partial_output = True
                    # A parsed verify decision is authoritative: pause the
                    # account immediately. A bare 710022004 (no decision) is the
                    # only case that may be resold, and only once — the first hit
                    # could be a false positive. A second 004 in the same turn
                    # confirms the flag and surfaces a 429 / needs_verification
                    # instead of hammering the risk-control endpoint further.
                    if exc.from_decision or emitted or exc.code != '710022004' or attempt >= 1:
                        raise
                    # A retry is a NEW client message, never a replayed one:
                    # rotate local_conversation_id/local_message_id/unique_key/
                    # block_id even when continuing an acknowledged chat.
                    if conversation_id and not entry:
                        payload = copy.deepcopy(payload)
                        rotate_payload_ids(
                            payload,
                            conversation_id=conversation_id,
                            section_id=section_id,
                            continue_conversation=True,
                        )
                    else:
                        if entry:
                            drop_reserved_branch = True
                            self._suspend_native_reuse(request.normalized_model)
                            self.native_sessions.release(
                                affinity_key, invalidate=True, conversation_id=reserved_branch,
                            )
                            reserved = False
                            entry = None
                            request._native_reused = False
                        payload = rotate_payload_ids(copy.deepcopy(fresh_payload))
                    continue
                except UpstreamError as exc:
                    # Preserve any buffered answer text before deciding whether
                    # the failure is safe to retry.
                    for kind, text in parser.flush_fallback():
                        if text:
                            emitted = True
                            yield kind, text
                    if parser.has_content():
                        request._had_partial_output = True
                    retryable = (
                        exc.code in {'710020702', 'upstream_replay'}
                        and not emitted
                        and not parser.has_content()
                        and not request._had_partial_output
                        and midstream_retries < 1
                        and attempt < len(CHALLENGE_RETRY_DELAYS)
                    )
                    if not retryable:
                        raise
                    midstream_retries += 1
                    if entry:
                        # Continuation itself is suspect: invalidate this branch
                        # and stop retrying native reuse for this model.
                        drop_reserved_branch = True
                        self._suspend_native_reuse(request.normalized_model)
                        self.native_sessions.release(
                            affinity_key, invalidate=True, conversation_id=reserved_branch,
                        )
                        reserved = False
                        entry = None
                        request._native_reused = False
                    # v1.4.0 retried with a byte-identical fresh_payload: same
                    # local_conversation_id, local_message_id, unique_key and
                    # block_id. Upstream treats that as a replay (710020702 /
                    # extra.is_replay), so the retry could never recover.
                    payload = rotate_payload_ids(copy.deepcopy(fresh_payload))
                    continue
                except Exception:
                    for kind, text in parser.flush_fallback():
                        if text:
                            emitted = True
                            yield kind, text
                    if parser.has_content():
                        request._had_partial_output = True
                    raise
        finally:
            if reserved:
                self.native_sessions.release(
                    affinity_key,
                    invalidate=drop_reserved_branch or not complete,
                    conversation_id=reserved_branch,
                )

    def _workspace(self, account: Account) -> Path:
        safe_id = "".join(
            character
            for character in account.id
            if character.isalnum() or character in {"-", "_"}
        )[:40] or "account"
        # The workspace is only a per-request path string echoed to the
        # upstream agent payload; the gateway never stores files there. Do not
        # create an empty directory per request (it leaked thousands of dirs).
        return (
            self.workspace_root
            / time.strftime("%Y-%m-%d")
            / f"{safe_id}-{uuid.uuid4().hex[:8]}"
        )

    def _start_log(
        self, request: ChatCompletionRequest, key_id: str = ""
    ) -> RequestLogEntry | None:
        if self.request_log is None:
            return None
        return self.request_log.start(
            model=request.normalized_model,
            stream=request.stream,
            meta={"messages": len(request.messages), "key_id": key_id,
                  "reasoning_effort": REASONING_LEVELS[resolve_reasoning_effort(request) - 3],
                  "output_limit": get_output_limit(request),
                  "affinity": (self.affinity.key(request) or '')[:12]},
        )

    def _log_usage(self, entry: RequestLogEntry | None, request: ChatCompletionRequest,
                   output: str, reasoning: str) -> None:
        if entry is None:
            return
        entry.meta['native_reused'] = request._native_reused
        from .context import estimate_request_tokens
        entry.input_tokens = estimate_request_tokens(request)
        entry.output_tokens = estimate_tokens(output)
        entry.reasoning_tokens = estimate_tokens(reasoning) if reasoning else 0
        entry.usage_estimated = True
        if request._official_usage:
            value = request._official_usage
            entry.input_tokens, entry.output_tokens = value['prompt_tokens'],value['completion_tokens']
            entry.total_tokens = value['total_tokens']
            entry.reasoning_tokens = value.get('completion_tokens_details',{}).get('reasoning_tokens')
            entry.cached_tokens = value.get('prompt_tokens_details',{}).get('cached_tokens')
            entry.usage_estimated = False
            entry.meta['usage_source'] = 'official'

    def _log_success(self, entry: RequestLogEntry | None) -> None:
        if self.request_log is not None and entry is not None:
            self.request_log.success(entry)

    def _log_failure(
        self, entry: RequestLogEntry | None, error: str
    ) -> None:
        if self.request_log is not None and entry is not None:
            self.request_log.failure(entry, error)

    def _log_interrupted(self, entry: RequestLogEntry | None) -> None:
        if (
            self.request_log is not None
            and entry is not None
            and entry.status == "running"
        ):
            self.request_log.failure(entry, "request ended before completion")
