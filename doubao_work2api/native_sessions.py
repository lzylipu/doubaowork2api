"""Bounded native conversation reuse with exact, scoped history validation."""
from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict


def _message_part(message):
    document = message.model_dump(exclude_none=True)
    part = {'role': document.get('role', '')}
    content = document.get('content')
    if content not in (None, ''):
        part['content'] = content
    if document.get('name'):
        part['name'] = document['name']
    if document.get('tool_call_id'):
        part['tool_call_id'] = document['tool_call_id']
    calls = document.get('tool_calls')
    if isinstance(calls, list) and calls:
        part['tool_calls'] = [
            {
                'id': call.get('id'),
                'name': (call.get('function') or {}).get('name'),
                'arguments': (call.get('function') or {}).get('arguments'),
            }
            for call in calls
            if isinstance(call, dict)
        ]
    return part


def _digest(parts):
    encoded = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def _merged_assistant_digest(parts):
    merged: dict = {'role': 'assistant'}
    contents = [part['content'] for part in parts if 'content' in part]
    if contents:
        merged['content'] = '\n\n'.join(contents)
    names = [part['name'] for part in parts if 'name' in part]
    if names:
        merged['name'] = names[0]
    calls = [call for part in parts for call in part.get('tool_calls', [])]
    if calls:
        merged['tool_calls'] = calls
    return _digest([merged])


def history_groups(messages):
    """Digest history as logical turns.

    Clients may send a tool-calling assistant turn either as one combined
    message or as a text message followed by a tool-calls message. Grouping
    consecutive assistant messages makes both forms validate against the same
    stored history.
    """
    groups: list[str] = []
    parts: list[dict] = []
    for message in messages:
        if message.role == 'assistant':
            parts.append(_message_part(message))
            continue
        if parts:
            groups.append(_merged_assistant_digest(parts))
            parts = []
        groups.append(_digest([_message_part(message)]))
    if parts:
        groups.append(_merged_assistant_digest(parts))
    return groups


def _match_prefix(groups, messages):
    """Return the raw message index where the stored history ends."""
    index = 0
    for group in groups:
        if index >= len(messages):
            return None
        if messages[index].role == 'assistant':
            parts = []
            while index < len(messages) and messages[index].role == 'assistant':
                parts.append(_message_part(messages[index]))
                index += 1
            if _merged_assistant_digest(parts) != group:
                return None
        else:
            if _digest([_message_part(messages[index])]) != group:
                return None
            index += 1
    return index if index < len(messages) else None


class NativeSessions:
    def __init__(self, ttl=1800, limit=512):
        self.ttl, self.limit = ttl, limit
        self.entries = OrderedDict()
        self.active = set()

    def reserve(self, key, account, request, signature):
        if not key or key in self.active:
            return None, False
        self.active.add(key)
        entry = self.entries.get(key)
        revision = hashlib.sha256(json.dumps([account.cookies, account.device_id, account.web_id],
            sort_keys=True).encode()).hexdigest()
        if entry and entry['expires'] > time.monotonic() and entry['account'] == account.id and entry['revision'] == revision and entry['signature'] == signature:
            count = _match_prefix(entry['groups'], request.messages)
            if count is not None:
                return {**entry, 'count': count}, True
        self.entries.pop(key, None)
        return None, True

    def save(self, key, account, signature, messages, conversation_id, section_id=''):
        if not key or not conversation_id:
            return
        revision = hashlib.sha256(json.dumps([account.cookies,account.device_id,account.web_id],sort_keys=True).encode()).hexdigest()
        self.entries[key] = {'account':account.id, 'revision':revision, 'signature':signature,
            'groups':history_groups(messages), 'conversation_id':conversation_id,
            'section_id':section_id, 'expires':time.monotonic()+self.ttl}
        self.entries.move_to_end(key)
        while len(self.entries) > self.limit:
            self.entries.popitem(last=False)

    def release(self, key, *, invalidate=False):
        self.active.discard(key)
        if invalidate:
            self.entries.pop(key, None)
