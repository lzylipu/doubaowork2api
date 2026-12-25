"""Message-scoped reconciliation of upstream text snapshots and deltas."""
from __future__ import annotations

import json
import logging
import time

from .errors import UpstreamError

logger = logging.getLogger(__name__)


class UpstreamTextParser:
    """Extract answer text from Doubao SSE frames.

    Doubao Work sends the complete answer through ``STREAM_CHUNK`` patch
    entries with ``patch_object=111`` / ``patch_value.tts_content``.  The older
    ``CHUNK_DELTA`` and ``text_block`` channels can be incomplete slices of the
    same answer.  When ``defer_fallback`` is enabled, secondary channels wait a
    short grace window for the authoritative channel.  If it never appears,
    buffered fallback is committed and subsequent slices stream incrementally
    instead of being held until the whole response finishes.
    """

    FALLBACK_GRACE_SECONDS = 1.5
    FALLBACK_MIN_READY_CHARS = 8
    FALLBACK_MIN_CHARS = 24

    def __init__(self, *, defer_fallback: bool = False):
        self.message = 'default'
        self.active = None
        self.reasoning_ids = set()
        self.text_kinds = {}
        self.emitted = {}
        self.last_text_kind = 'content'
        self.defer_fallback = bool(defer_fallback)
        self.content_mode = 'unknown'
        self._fallback_deltas: list[str] = []
        self._fallback_blocks: list[str] = []
        self._fallback_snapshot = ''
        self._fallback_brief = ''
        self._last_fallback_delta = ''
        self._last_fallback_block = ''
        self.fallback_source = ''
        self._tts_seen = False
        self._fallback_started_at: float | None = None
        self._fallback_delta_emitted = ''
        self._fallback_block_emitted = ''

    def _select(self, identity):
        if identity is not None and str(identity) != self.message:
            self.message, self.active = str(identity), None
            self.reasoning_ids.clear()
            self.last_text_kind = 'content'

    def _text(self, key, kind, text, source, append):
        if not isinstance(text, str) or not text:
            return
        # Reasoning output is independent from the answer text channels and
        # can still be streamed immediately.
        if kind == 'reasoning' and self.defer_fallback:
            yield from self._reasoning_text(key, text)
            return
        if self.defer_fallback:
            if self.content_mode == 'tts':
                return
            if self.content_mode == 'fallback':
                yield from self._stream_committed_fallback(kind, text, source, append)
                return
            if source == 'delta':
                if text == self._last_fallback_delta:
                    return
                self._last_fallback_delta = text
                self._fallback_deltas.append(text)
                self._note_fallback_buffer(text)
            elif source == 'blocks':
                if text == self._last_fallback_block:
                    return
                self._last_fallback_block = text
                self._fallback_blocks.append(text)
                self._note_fallback_buffer(text)
            elif source == 'snapshot':
                self._fallback_snapshot = text
                self._note_fallback_buffer(text)
            yield from ()
            return
        slot = (key, kind)
        previous = self.emitted.get(slot, '')
        if not previous:
            self.emitted[slot] = text
            yield kind, text
            return
        if append:
            # Upstream may deliver the same output through two channels
            # (CHUNK_DELTA and STREAM_CHUNK patch blocks) in interleaved order.
            # Both are incremental text; only skip an exact repeat of the tail.
            if previous.endswith(text):
                return
            if text.startswith(previous):
                delta = text[len(previous):]
            else:
                delta = text
        else:
            # Snapshots (FULL_MSG_NOTIFY / content_block) carry the full text.
            if text.startswith(previous):
                delta = text[len(previous):]
            elif previous.startswith(text):
                return
            else:
                # A snapshot rewrote already-streamed text. OpenAI streaming
                # has no retraction frame; keep the emitted transcript stable
                # instead of failing the whole request.
                logger.warning(
                    "Upstream snapshot diverged from streamed text (channel=%s, "
                    "message=%s, previous=%d chars, snapshot=%d chars); keeping streamed text.",
                    source, self.message, len(previous), len(text),
                )
                return
        if delta:
            self.emitted[slot] = previous + delta
            yield kind, delta

    def _note_fallback_buffer(self, text: str) -> None:
        if text.strip() and self._fallback_started_at is None:
            self._fallback_started_at = time.monotonic()

    def _stream_committed_fallback(self, kind, text, source, append):
        """Stream incremental fallback after it has been committed.

        Only one source is kept so overlapping text channels cannot duplicate
        the answer.  Full snapshots emit only their newly appended suffix.
        """
        if not text:
            return
        if self.fallback_source and source != self.fallback_source:
            return
        if source == 'delta':
            if text == self._last_fallback_delta:
                return
            self._last_fallback_delta = text
            self._fallback_delta_emitted += text
            yield kind, text
        elif source == 'blocks':
            if append:
                if text == self._last_fallback_block:
                    return
                self._last_fallback_block = text
                self._fallback_block_emitted += text
                yield kind, text
                return
            previous = self._fallback_block_emitted
            if text.startswith(previous):
                delta = text[len(previous):]
                self._fallback_block_emitted = text
                if delta:
                    yield kind, delta
            elif previous.startswith(text):
                return
            else:
                logger.warning(
                    "Committed fallback block rewrote streamed text (message=%s, previous=%d chars, snapshot=%d chars); keeping streamed text.",
                    self.message, len(previous), len(text),
                )
        elif source == 'snapshot':
            previous = self._fallback_snapshot
            if text.startswith(previous):
                delta = text[len(previous):]
                self._fallback_snapshot = text
                if delta:
                    yield kind, delta
            elif previous.startswith(text):
                return
            else:
                logger.warning(
                    "Committed fallback snapshot diverged from streamed text (message=%s, previous=%d chars, snapshot=%d chars); keeping streamed text.",
                    self.message, len(previous), len(text),
                )

    def _reasoning_text(self, key, text):
        slot = (key, 'reasoning')
        previous = self.emitted.get(slot, '')
        if not previous:
            self.emitted[slot] = text
            yield 'reasoning', text
            return
        if previous.endswith(text):
            return
        if text.startswith(previous):
            delta = text[len(previous):]
        else:
            delta = text
        if delta:
            self.emitted[slot] = previous + delta
            yield 'reasoning', delta

    def _tts_content(self, text):
        if not isinstance(text, str) or not text:
            return
        if self.content_mode == 'fallback':
            # Fallback has already been streamed to the client; switching to
            # tts_content now would repeat the answer.
            return
        self._tts_seen = True
        if self.content_mode != 'tts':
            # The authoritative complete channel has arrived. Discard buffered
            # secondary slices; they may miss the opening or closing text.
            self.content_mode = 'tts'
            self._fallback_deltas.clear()
            self._fallback_blocks.clear()
            self._fallback_snapshot = ''
            self._fallback_brief = ''
            self._last_fallback_delta = ''
            self._last_fallback_block = ''
        yield 'content', text

    def _tts_patches(self, payload):
        patches = payload.get('patch_op')
        if not isinstance(patches, list):
            return
        for patch in patches:
            if not isinstance(patch, dict):
                continue
            if str(patch.get('patch_object')) != '111':
                continue
            value = patch.get('patch_value')
            if not isinstance(value, dict):
                continue
            yield from self._tts_content(value.get('tts_content'))

    def _blocks(self, blocks, append, source):
        from .protocol import _text_block_kind
        if not isinstance(blocks, list):
            return
        for block in blocks:
            if isinstance(block, dict) and block.get('block_type') == 10040 and isinstance(block.get('block_id'), str):
                self.reasoning_ids.add(block['block_id'])
        collected_content = []
        for block in blocks:
            if not isinstance(block, dict) or block.get('block_type') != 10000:
                continue
            info = block.get('content', {}).get('text_block', {}) if isinstance(block.get('content'), dict) else {}
            if not isinstance(info, dict):
                continue
            key = self.message, str(block.get('block_id') or 'default')
            kind = _text_block_kind(block, self.reasoning_ids)
            if any(isinstance(info.get(name), str) and 'deep_think' in info[name].lower() for name in ('icon_url', 'icon_url_dark')):
                kind = 'reasoning'
            self.active, self.last_text_kind = key, kind
            self.text_kinds[key] = kind
            value = info.get('text')
            if self.defer_fallback and kind == 'content' and self.content_mode != 'fallback':
                collected_content.append(value if isinstance(value, str) else '')
            else:
                yield from self._text(key, kind, value, source, append)
        if self.defer_fallback and collected_content and self.content_mode != 'fallback':
            value = ''.join(collected_content)
            if source == 'snapshot':
                # FULL_MSG_NOTIFY carries a full answer snapshot. Keep it as a
                # fallback candidate, separate from incremental block slices.
                if value and self.content_mode != 'tts':
                    self._fallback_snapshot = value
                    self._note_fallback_buffer(value)
            elif source == 'blocks' and value and self.content_mode != 'tts':
                if value != self._last_fallback_block:
                    self._last_fallback_block = value
                    self._fallback_blocks.append(value)
                    self._note_fallback_buffer(value)

    def feed(self, payload):
        from .protocol import extract_text_fragments
        event = payload.get('_event', '')
        meta = payload.get('meta')
        self._select(payload.get('message_id') or (meta.get('message_id') if isinstance(meta, dict) else None))

        # Authoritative answer channel: patch_object=111 -> tts_content.
        if event == 'STREAM_CHUNK':
            yield from self._tts_patches(payload)

        if event == 'SSE_REPLY_END':
            attrs = payload.get('msg_finish_attr')
            brief = payload.get('brief')
            if isinstance(attrs, dict) and isinstance(attrs.get('brief'), str):
                brief = attrs.get('brief')
            if isinstance(brief, str) and brief and self.content_mode != 'tts':
                self._fallback_brief = brief
            return

        if event == 'FULL_MSG_NOTIFY':
            message = payload.get('message', {})
            if not isinstance(message, dict) or str(message.get('user_type', 2)) != '2':
                return
            self._select(message.get('message_id'))
            blocks = message.get('content_block')
            if blocks is None and isinstance(message.get('content'), str):
                try:
                    blocks = json.loads(message['content'])
                except ValueError:
                    raise UpstreamError('上游完整消息不是有效 JSON。', code='invalid_upstream_snapshot') from None
            if self.defer_fallback:
                yield from self._blocks(blocks, False, 'snapshot')
            else:
                yield from self._blocks(blocks, False, 'blocks')
            return

        if event == 'CHUNK_DELTA' and isinstance(payload.get('text'), str):
            key = (self.message, str(payload['block_id'])) if payload.get('block_id') else self.active or (self.message, 'default')
            kind = 'reasoning' if payload.get('_thinking') is True else 'content' if payload.get('_thinking') is False else self.text_kinds.get(key, self.last_text_kind)
            yield from self._text(key, kind, payload['text'], 'delta', True)
            return

        handled = False
        content = payload.get('content')
        if isinstance(content, dict) and isinstance(content.get('content_block'), list):
            handled = True
            yield from self._blocks(content['content_block'], False, 'blocks')
        for patch in payload.get('patch_op', []) if isinstance(payload.get('patch_op', []), list) else []:
            if not isinstance(patch, dict) or not isinstance(patch.get('patch_value'), dict):
                continue
            blocks = patch['patch_value'].get('content_block')
            if isinstance(blocks, list):
                handled = True
                yield from self._blocks(blocks, patch.get('patch_type') in {1, '1'}, 'blocks')
        if not handled:
            # Generic OpenAI-shaped or unknown frames are not part of Doubao's
            # multi-channel stream; keep their existing immediate behavior.
            yield from extract_text_fragments(payload, reasoning_ids=self.reasoning_ids)

    def _fallback_candidates(self):
        return [
            ('snapshot', self._fallback_snapshot),
            ('delta', ''.join(self._fallback_deltas)),
            ('blocks', ''.join(self._fallback_blocks)),
            ('brief', self._fallback_brief),
        ]

    def _best_fallback(self):
        return max(
            self._fallback_candidates(),
            key=lambda item: len(item[1].strip()) if isinstance(item[1], str) else 0,
        )

    def _choose_fallback(self):
        source, text = self._best_fallback()
        self.fallback_source = source
        return text

    def poll_fallback(self, *, now: float | None = None):
        """Commit and stream fallback once a short grace window or size is met."""
        if self.content_mode != 'unknown':
            return
        _, text = self._best_fallback()
        stripped = text.strip() if isinstance(text, str) else ''
        if len(stripped) < self.FALLBACK_MIN_READY_CHARS:
            return
        current = time.monotonic() if now is None else now
        if self._fallback_started_at is None:
            self._fallback_started_at = current
            return
        elapsed = max(0.0, current - self._fallback_started_at)
        boundary = any(character in stripped for character in '。！？!?\n')
        if (
            elapsed >= self.FALLBACK_GRACE_SECONDS
            or len(stripped) >= self.FALLBACK_MIN_CHARS
            or (boundary and len(stripped) >= self.FALLBACK_MIN_READY_CHARS)
        ):
            yield from self.flush_fallback()

    def has_content(self):
        """Whether any answer text was seen or queued, even if still buffered."""
        if self._tts_seen:
            return True
        if self.content_mode == 'fallback':
            return True
        return bool(
            self._fallback_deltas
            or self._fallback_blocks
            or self._fallback_snapshot
            or self._fallback_brief
        )

    def buffered_content_length(self):
        if self.content_mode in {'tts', 'fallback'}:
            return 0
        return max(
            len(self._fallback_snapshot.strip()) if self._fallback_snapshot else 0,
            len(''.join(self._fallback_deltas).strip()),
            len(''.join(self._fallback_blocks).strip()),
            len(self._fallback_brief.strip()) if self._fallback_brief else 0,
        )

    def flush_fallback(self):
        """Commit the best buffered fallback and stream it immediately."""
        if self.content_mode in {'tts', 'fallback'}:
            return
        text = self._choose_fallback()
        if not text or not text.strip():
            return
        self.content_mode = 'fallback'
        self._fallback_started_at = None
        if self.fallback_source == 'delta':
            self._fallback_delta_emitted = text
        elif self.fallback_source == 'blocks':
            self._fallback_block_emitted = text
        elif self.fallback_source == 'snapshot':
            self._fallback_snapshot = text
        yield 'content', text

    def finish(self):
        """Flush the best buffered fallback when tts_content never appeared."""
        yield from self.flush_fallback()
