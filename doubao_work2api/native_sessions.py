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
    """Bounded cache of native conversations.

    One logical affinity key may legitimately see multiple conversation
    branches (for example, a retried request, an edited message, or a sub-agent
    sharing a session id).  Keep several branches per key and reuse the one
    whose stored history has the longest matching prefix.
    """

    def __init__(self, ttl=1800, limit=512, branches_per_key=8):
        self.ttl, self.limit = ttl, limit
        self.branches_per_key = max(1, int(branches_per_key))
        # key -> OrderedDict(conversation_id -> entry)
        self.entries: OrderedDict[str, OrderedDict[str, dict]] = OrderedDict()
        self.active = set()

    @staticmethod
    def _revision(account):
        return hashlib.sha256(json.dumps(
            [account.cookies, account.device_id, account.web_id],
            sort_keys=True,
        ).encode()).hexdigest()

    def _branch_count(self):
        return sum(len(branches) for branches in self.entries.values())

    def _drop_branch(self, key, conversation_id):
        branches = self.entries.get(key)
        if not branches:
            return
        branches.pop(conversation_id, None)
        if not branches:
            self.entries.pop(key, None)

    def _evict_global(self):
        while self.entries and self._branch_count() > self.limit:
            key, branches = next(iter(self.entries.items()))
            branches.popitem(last=False)
            if not branches:
                self.entries.pop(key, None)

    def reserve(self, key, account, request, signature):
        if not key or key in self.active:
            return None, False
        self.active.add(key)
        branches = self.entries.get(key)
        if not branches:
            return None, True
        now = time.monotonic()
        for conversation_id in list(branches):
            if branches[conversation_id].get('expires', 0) <= now:
                branches.pop(conversation_id, None)
        if not branches:
            self.entries.pop(key, None)
            return None, True
        revision = self._revision(account)
        best = None
        for conversation_id, entry in branches.items():
            if (
                entry.get('account') != account.id
                or entry.get('revision') != revision
                or entry.get('signature') != signature
            ):
                continue
            count = _match_prefix(entry['groups'], request.messages)
            if count is not None and (best is None or count > best[1]):
                best = (entry, count, conversation_id)
        if best is not None:
            entry, count, conversation_id = best
            branches.move_to_end(conversation_id)
            self.entries.move_to_end(key)
            return {**entry, 'count': count}, True
        return None, True

    def save(self, key, account, signature, messages, conversation_id, section_id=''):
        if not key or not conversation_id:
            return
        revision = self._revision(account)
        branches = self.entries.setdefault(key, OrderedDict())
        branches[conversation_id] = {
            'account': account.id,
            'revision': revision,
            'signature': signature,
            'groups': history_groups(messages),
            'conversation_id': conversation_id,
            'section_id': section_id,
            'expires': time.monotonic() + self.ttl,
        }
        branches.move_to_end(conversation_id)
        while len(branches) > self.branches_per_key:
            branches.popitem(last=False)
        self.entries.move_to_end(key)
        self._evict_global()

    def release(self, key, *, invalidate=False, conversation_id=''):
        self.active.discard(key)
        if not invalidate or not key:
            return
        if conversation_id:
            self._drop_branch(key, conversation_id)
        else:
            self.entries.pop(key, None)
