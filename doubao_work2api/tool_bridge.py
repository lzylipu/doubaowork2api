from __future__ import annotations

import copy
import json
import re
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .errors import GatewayError
from .models import ChatMessage


class ToolBridgeRequestError(GatewayError):
    status_code = 400
    error_type = "invalid_request_error"
    code = "invalid_tool_request"


class ToolBridgeResponseError(GatewayError):
    status_code = 502
    error_type = "upstream_error"
    code = "invalid_tool_response"


class _ToolFunctionDefinition(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = Field(min_length=1, max_length=64)
    description: str | None = None
    parameters: dict[str, Any] | None = None
    strict: bool | None = None


class _ToolDefinition(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: Literal["function"]
    function: _ToolFunctionDefinition


class _FunctionCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    arguments: str


class _ToolEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["tool_calls"]
    tool_calls: list[_FunctionCall]
    content: str | None = None


_ENVELOPE_START = '{"type":"tool_calls","tool_calls":'
_ENVELOPE_MARKER = '{"type":"tool_calls"'
_EMBEDDED_ENVELOPE_RE = re.compile(r'\{\s*"type"\s*:\s*"tool_calls"\s*,')
_DECOY_LINE = re.compile(r'^\s*[,;{}\[\]]+\s*$')
_DEBRIS_LINE = re.compile(r'^\s*(?:content\s*:\s*null\s*[,;}]?|```(?:json)?)\s*$', re.IGNORECASE)
_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MARKDOWN_FENCE = re.compile(
    r"\A\s*```(?:json)?[ \t]*\r?\n.*?\r?\n```\s*\Z",
    re.DOTALL | re.IGNORECASE,
)
_MAX_TOOLS = 128
_MAX_HISTORY_CALLS = 128
_MAX_PARALLEL_CALLS = 16
_MAX_ARGUMENT_BYTES = 1_048_576
_MAX_ARGUMENT_DEPTH = 64
_MAX_ENVELOPE_BYTES = 8_388_608
_MISSING = object()


def validate_tools(
    tools: Any = None,
    tool_choice: Any = None,
    parallel_tool_calls: bool | None = True,
) -> None:
    """Validate OpenAI function-tool fields without mutating the caller's data."""
    normalized = _normalize_tools(tools)
    choice = _normalize_tool_choice(tool_choice)
    _normalize_parallel_tool_calls(parallel_tool_calls)
    _validate_choice_against_tools(choice, normalized)


def render_tool_instructions(
    tools: Any = None,
    tool_choice: Any = None,
    parallel_tool_calls: bool | None = True,
) -> str:
    """Render the strict text protocol used when function tools are declared."""
    normalized = _normalize_tools(tools)
    choice = _normalize_tool_choice(tool_choice)
    parallel = _normalize_parallel_tool_calls(parallel_tool_calls)
    _validate_choice_against_tools(choice, normalized)
    if not normalized:
        return ""

    names = [tool["function"]["name"] for tool in normalized]
    if choice[0] == "none":
        return (
            "TOOL CALLING PROTOCOL\n"
            f"The available tool names are: {_json(names)}.\n"
            "Tool choice is none for this turn. Do not call any tool and do "
            "not emit a tool-call envelope; answer with ordinary text."
        )

    mode = _render_choice(choice)
    if choice[0] == "function":
        parallel_rule = (
            "Parallel tool calls are allowed, but this choice requires exactly "
            "one call to the selected function."
        )
    elif not parallel:
        parallel_rule = (
            "Parallel tool calls are disabled: return at most one call."
        )
    else:
        parallel_rule = (
            f"Parallel tool calls are allowed, with at most "
            f"{_MAX_PARALLEL_CALLS} calls in one response."
        )

    lines = [
        "TOOL CALLING PROTOCOL",
        "The tools below are the only tools you may call. Tool execution is "
        "performed by the caller; never claim that a tool has already run.",
        "Important: there is NO native function-calling channel here. The "
        "only supported way to call a tool is to write the JSON envelope "
        "below as ordinary assistant text; do not use a built-in tool-call "
        "channel or emit a tool-call object by itself.",
        mode,
        parallel_rule,
        "To call tools, write the JSON envelope below as ordinary assistant "
        "text, with no Markdown fence. You may put one brief sentence of "
        "progress before the envelope. Use this exact shape:",
        _ENVELOPE_START
        + '[{"name":"<declared function name>","arguments":"<JSON object string>"}]'
        + ',"content":null}',
        "Put parallel calls in the same tool_calls array (at most "
        f"{_MAX_PARALLEL_CALLS}); never repeat the same call. "
        "Each arguments value must be a JSON-encoded object string, not a JSON "
        "object. If there is no call, return ordinary text and do not emit the "
        "envelope. Never invent a tool name or call a tool not listed below.",
        "This rule is absolute: never invent a tool name.",
        "Declared functions:",
        _json(normalized),
    ]
    return "\n".join(lines)


def render_tool_history(message: ChatMessage) -> str | None:
    """Render assistant tool calls or a tool result for the text-only upstream."""
    if not isinstance(message, ChatMessage):
        raise ToolBridgeRequestError(
            "message must be a ChatMessage.", code="invalid_tool_history"
        )

    extras = getattr(message, "__pydantic_extra__", None) or {}
    raw_calls = _message_field(message, extras, "tool_calls")
    if message.role == "tool":
        call_id = _message_field(message, extras, "tool_call_id")
        if not isinstance(call_id, str) or not call_id.strip():
            raise ToolBridgeRequestError(
                "A tool message must have a non-empty tool_call_id.",
                code="invalid_tool_history",
            )
        name = message.name
        if name is not None:
            _validate_name(name, "tool history name")
        return _json(
            {
                "type": "tool_result",
                "tool_call_id": call_id,
                "name": name,
                "content": message.content,
            }
        )

    if raw_calls is None:
        return None
    if message.role != "assistant":
        raise ToolBridgeRequestError(
            "Only assistant messages may contain tool_calls.",
            code="invalid_tool_history",
        )
    calls = _validate_history_calls(raw_calls)
    return _json({"type": "tool_calls", "tool_calls": calls})


def parse_tool_response(
    text: Any,
    tools: Any = None,
    tool_choice: Any = None,
    parallel_tool_calls: bool | None = True,
) -> tuple[str | None, list[dict[str, Any]]]:
    """Parse an upstream answer into visible text and validated OpenAI tool calls."""
    normalized = _normalize_tools(tools)
    choice = _normalize_tool_choice(tool_choice)
    parallel = _normalize_parallel_tool_calls(parallel_tool_calls)
    _validate_choice_against_tools(choice, normalized)
    if not isinstance(text, str):
        raise ToolBridgeResponseError(
            "The model response must be text.", code="invalid_tool_response"
        )
    if not normalized or choice[0] == "none":
        return text, []
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ToolBridgeResponseError(
            "The model response is not valid UTF-8 text.",
            code="invalid_tool_response",
        ) from exc
    if len(encoded) > _MAX_ENVELOPE_BYTES:
        raise ToolBridgeResponseError(
            "The model response exceeds the maximum tool-envelope size.",
            code="response_too_large",
        )

    candidate = text.strip()
    strict = candidate
    if _MARKDOWN_FENCE.fullmatch(candidate):
        lines = candidate.splitlines()
        strict = "\n".join(lines[1:-1]).strip()
    raw = _decode_tool_envelope(strict) if strict else None
    if isinstance(raw, dict) and raw.get("type") == "tool_calls":
        envelope = _parse_envelope(raw)
        calls = _finalize_calls(envelope.tool_calls, choice, parallel, normalized)
        return envelope.content, calls

    embedded = _extract_embedded_envelopes(text)
    if embedded:
        raws, spans = embedded
        calls: list[_FunctionCall] = []
        seen: set[tuple[str, str]] = set()
        for raw in raws:
            envelope = _parse_envelope(raw)
            for call in _validate_model_calls(envelope.tool_calls):
                key = (call.name, call.arguments)
                if key in seen:
                    continue
                seen.add(key)
                calls.append(call)
        result = _build_tool_calls(calls, choice, parallel, normalized)
        content = _clean_embedded_content(text, spans)
        return content, result

    if _looks_like_tool_envelope(text):
        # The model wrote a tool-call envelope that could not be decoded
        # (truncated output, alternate shape, ...). Never leak raw envelope
        # JSON to the user; surface a retryable gateway error instead.
        raise ToolBridgeResponseError(
            "The model returned an incomplete or malformed tool-call envelope.",
            code="invalid_tool_response",
        )

    if choice[0] in {"required", "function"}:
        if not (candidate.startswith("{") or candidate.startswith('"')):
            raise ToolBridgeResponseError(
                "The model did not return the required tool-call envelope.",
                code="tool_call_required",
            )
        raise ToolBridgeResponseError(
            "The model returned malformed tool-call JSON.",
            code="invalid_tool_response",
        )
    return text, []


def _looks_like_model_call(call: Any) -> bool:
    if not isinstance(call, dict):
        return False
    if isinstance(call.get("name"), str):
        return True
    function = call.get("function")
    return isinstance(function, dict) and isinstance(function.get("name"), str)


def _looks_like_tool_envelope(text: str) -> bool:
    return bool(_EMBEDDED_ENVELOPE_RE.search(text))


def _extract_embedded_envelopes(
    text: str,
) -> tuple[list[dict[str, Any]], list[tuple[int, int]]] | None:
    """Find one or more tool-call envelopes mixed into ordinary prose."""
    raws: list[dict[str, Any]] = []
    spans: list[tuple[int, int]] = []
    position = 0
    for match in _EMBEDDED_ENVELOPE_RE.finditer(text):
        if match.start() < position:
            continue
        decoded = _decode_object_at(text, match.start())
        if decoded is None:
            continue
        obj, end = decoded
        if not isinstance(obj, dict) or obj.get("type") != "tool_calls":
            continue
        raw_calls = obj.get("tool_calls")
        if (
            not isinstance(raw_calls, list)
            or not raw_calls
            or not all(_looks_like_model_call(call) for call in raw_calls)
        ):
            continue
        raws.append(obj)
        spans.append((match.start(), end))
        position = end
    if not raws:
        return None
    return raws, spans


def _decode_object_at(text: str, start: int) -> tuple[Any, int] | None:
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                chunk = text[start : index + 1]
                try:
                    value = json.loads(
                        chunk, parse_constant=_reject_json_constant
                    )
                except (ValueError, RecursionError):
                    value = _repair_explicit_envelope(chunk)
                    if value is None:
                        return None
                return value, index + 1
    return None


def _clean_embedded_content(
    text: str, spans: list[tuple[int, int]]
) -> str | None:
    parts: list[str] = []
    last = 0
    for start, end in spans:
        parts.append(text[last:start])
        last = end
    parts.append(text[last:])
    residual = "".join(parts)
    lines: list[str] = []
    for line in residual.splitlines():
        stripped = line.strip()
        if _DEBRIS_LINE.fullmatch(stripped) or _DECOY_LINE.fullmatch(
            stripped
        ):
            continue
        lines.append(line.rstrip())
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return cleaned or None


def unstreamed_remainder(streamed: str, full: str) -> str:
    """Return the part of ``full`` the client has not seen yet.

    Whitespace runs may collapse while cleaning embedded envelopes, so the
    comparison tolerates different whitespace lengths.
    """
    if not full:
        return ""
    if not streamed.strip():
        return full
    i = j = 0
    while i < len(streamed) and j < len(full):
        if streamed[i] == full[j]:
            i += 1
            j += 1
        elif streamed[i].isspace() and full[j].isspace():
            while i < len(streamed) and streamed[i].isspace():
                i += 1
            while j < len(full) and full[j].isspace():
                j += 1
        else:
            return ""
    if i < len(streamed):
        return ""
    return full[j:]


def _finalize_calls(
    raw_calls: list[_FunctionCall],
    choice: tuple[str, str | None],
    parallel: bool,
    normalized: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    calls = _validate_model_calls(raw_calls)
    return _build_tool_calls(calls, choice, parallel, normalized)


def _build_tool_calls(
    calls: list[_FunctionCall],
    choice: tuple[str, str | None],
    parallel: bool,
    normalized: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not calls:
        raise ToolBridgeResponseError(
            "A tool-call envelope must contain at least one call.",
            code="invalid_tool_response",
        )
    if len(calls) > _MAX_PARALLEL_CALLS:
        raise ToolBridgeResponseError(
            f"The model returned more than {_MAX_PARALLEL_CALLS} tool calls.",
            code="too_many_tool_calls",
        )
    if not parallel and len(calls) > 1:
        raise ToolBridgeResponseError(
            "The model returned multiple tool calls while parallel calls are disabled.",
            code="parallel_tool_calls_disabled",
        )
    if choice[0] == "function":
        if len(calls) != 1 or calls[0].name != choice[1]:
            raise ToolBridgeResponseError(
                f"The model must call only {choice[1]!r} for this request.",
                code="tool_choice_violation",
            )

    by_name = {tool["function"]["name"]: tool for tool in normalized}
    result: list[dict[str, Any]] = []
    for call in calls:
        definition = by_name.get(call.name)
        if definition is None:
            raise ToolBridgeResponseError(
                f"The model called undeclared function {call.name!r}.",
                code="undeclared_tool",
            )
        _decode_arguments(call.arguments)
        result.append(
            {
                "id": _new_call_id(),
                "type": "function",
                "function": {
                    "name": call.name,
                    # Preserve the provider's valid JSON text verbatim.
                    "arguments": call.arguments,
                },
            }
        )
    return result


class ToolEnvelopeStreamGate:
    """Hold back only text that may begin a tool-call envelope.

    Ordinary answer text streams immediately. A bare JSON object that could be
    an envelope stays buffered until it diverges or the stream ends. A Markdown
    fence is inspected only until its first body character proves whether it
    starts a tool envelope: ordinary code blocks then stream normally, while a
    fenced envelope remains buffered so ``parse_tool_response`` can consume it
    without leaking raw JSON.
    """

    def __init__(self) -> None:
        self.buffer = ""

    def feed(self, chunk: str) -> str:
        self.buffer += chunk
        out: list[str] = []
        while self.buffer:
            if self.buffer.startswith(("{", "`")):
                if _could_start_envelope(self.buffer):
                    break
                out.append(self.buffer[0])
                self.buffer = self.buffer[1:]
                continue
            index = self._next_marker_start(self.buffer)
            if index == -1:
                out.append(self.buffer)
                self.buffer = ""
                break
            if index > 0:
                out.append(self.buffer[:index])
                self.buffer = self.buffer[index:]
                continue
            out.append(self.buffer[0])
            self.buffer = self.buffer[1:]
        return "".join(out)

    def flush(self) -> str:
        rest = self.buffer
        self.buffer = ""
        return rest

    @staticmethod
    def _next_marker_start(buffer: str) -> int:
        positions = [p for p in (buffer.find("{"), buffer.find("`")) if p != -1]
        return min(positions) if positions else -1


def _could_start_envelope(buffer: str) -> bool:
    if buffer.startswith("`"):
        if not buffer.startswith("```"):
            return "```".startswith(buffer)
        newline = buffer.find("\n", 3)
        if newline == -1:
            # Fence header (optional info string) is still incomplete.
            return True
        body = buffer[newline + 1 :].lstrip()
        if not body:
            return True
        if not body.startswith("{"):
            # Ordinary code block: release the fence and stream normally.
            return False
        normalized = re.sub(r"\s+", "", body)
        return (
            _ENVELOPE_MARKER.startswith(normalized)
            or normalized.startswith(_ENVELOPE_MARKER)
        )
    normalized = re.sub(r"\s+", "", buffer)
    if not normalized.startswith("{"):
        return buffer.lstrip().startswith("{")
    return (
        _ENVELOPE_MARKER.startswith(normalized)
        or normalized.startswith(_ENVELOPE_MARKER)
    )


def _normalize_tools(tools: Any) -> list[dict[str, Any]]:
    if tools is None:
        return []
    if not isinstance(tools, list):
        raise ToolBridgeRequestError(
            "tools must be a list or null.", code="invalid_tools"
        )
    if len(tools) > _MAX_TOOLS:
        raise ToolBridgeRequestError(
            f"At most {_MAX_TOOLS} tools may be declared.",
            code="too_many_tools",
        )
    normalized: list[dict[str, Any]] = []
    names: set[str] = set()
    for index, item in enumerate(tools):
        if not isinstance(item, dict):
            raise ToolBridgeRequestError(
                f"tools[{index}] must be an object.", code="invalid_tools"
            )
        try:
            tool = _ToolDefinition.model_validate(item)
        except ValidationError as exc:
            raise ToolBridgeRequestError(
                f"tools[{index}] is not a valid function tool.",
                code="invalid_tools",
            ) from exc
        try:
            _json(item)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ToolBridgeRequestError(
                f"tools[{index}] contains a non-JSON-safe value.",
                code="invalid_tools",
            ) from exc
        name = tool.function.name
        if not _NAME_PATTERN.fullmatch(name):
            raise ToolBridgeRequestError(
                f"tools[{index}].function.name is invalid.",
                code="invalid_tool_name",
            )
        if name in names:
            raise ToolBridgeRequestError(
                f"Duplicate tool name: {name}.",
                code="duplicate_tool",
            )
        names.add(name)
        normalized.append(copy.deepcopy(item))
    return normalized


def _normalize_tool_choice(
    tool_choice: Any,
) -> tuple[str, str | None]:
    if tool_choice is None:
        return "auto", None
    if isinstance(tool_choice, str):
        if tool_choice not in {"auto", "none", "required"}:
            raise ToolBridgeRequestError(
                "tool_choice must be auto, none, required, or a function object.",
                code="invalid_tool_choice",
            )
        return tool_choice, None
    if not isinstance(tool_choice, dict):
        raise ToolBridgeRequestError(
            "tool_choice must be a string or an object.",
            code="invalid_tool_choice",
        )
    if set(tool_choice) != {"type", "function"}:
        raise ToolBridgeRequestError(
            "A function tool_choice must contain only type and function.",
            code="invalid_tool_choice",
        )
    function = tool_choice.get("function")
    if (
        tool_choice.get("type") != "function"
        or not isinstance(function, dict)
        or set(function) != {"name"}
        or not isinstance(function.get("name"), str)
    ):
        raise ToolBridgeRequestError(
            "tool_choice.function must contain exactly one string name.",
            code="invalid_tool_choice",
        )
    name = function["name"]
    _validate_name(name, "tool_choice.function.name")
    return "function", name


def _normalize_parallel_tool_calls(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, bool):
        raise ToolBridgeRequestError(
            "parallel_tool_calls must be a boolean.",
            code="invalid_parallel_tool_calls",
        )
    return value


def _validate_choice_against_tools(
    choice: tuple[str, str | None], tools: list[dict[str, Any]]
) -> None:
    if choice[0] in {"required", "function"} and not tools:
        raise ToolBridgeRequestError(
            "tool_choice requires at least one declared tool.",
            code="tool_choice_without_tools",
        )
    if choice[0] == "function":
        names = {tool["function"]["name"] for tool in tools}
        if choice[1] not in names:
            raise ToolBridgeRequestError(
                f"tool_choice references undeclared function {choice[1]!r}.",
                code="undeclared_tool_choice",
            )


def _validate_name(name: Any, label: str) -> None:
    if not isinstance(name, str) or not _NAME_PATTERN.fullmatch(name):
        raise ToolBridgeRequestError(
            f"{label} is invalid.", code="invalid_tool_name"
        )


def _render_choice(choice: tuple[str, str | None]) -> str:
    if choice[0] == "auto":
        return (
            "Tool choice is auto: call one or more tools only when they are "
            "needed; otherwise answer normally."
        )
    if choice[0] == "required":
        return "Tool choice is required: you must return at least one tool call."
    return (
        "Tool choice is fixed: you must call only "
        f"{_json(choice[1])} exactly once."
    )


def _validate_history_calls(raw_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_calls, list) or not raw_calls:
        raise ToolBridgeRequestError(
            "Assistant tool_calls must be a non-empty list.",
            code="invalid_tool_history",
        )
    if len(raw_calls) > _MAX_HISTORY_CALLS:
        raise ToolBridgeRequestError(
            "Assistant tool_calls cannot exceed "
            f"{_MAX_HISTORY_CALLS} entries.",
            code="invalid_tool_history",
        )
    result: list[dict[str, Any]] = []
    ids: set[str] = set()
    for index, raw in enumerate(raw_calls):
        if not isinstance(raw, dict) or set(raw) != {"id", "type", "function"}:
            raise ToolBridgeRequestError(
                f"tool_calls[{index}] must contain id, type, and function.",
                code="invalid_tool_history",
            )
        call_id = raw.get("id")
        function = raw.get("function")
        if (
            not isinstance(call_id, str)
            or not call_id.strip()
            or raw.get("type") != "function"
            or not isinstance(function, dict)
            or not {"name"} <= set(function)
            or not set(function) <= {"name", "arguments"}
        ):
            raise ToolBridgeRequestError(
                f"tool_calls[{index}] is malformed.",
                code="invalid_tool_history",
            )
        if call_id in ids:
            raise ToolBridgeRequestError(
                f"Duplicate tool call id: {call_id}.",
                code="invalid_tool_history",
            )
        ids.add(call_id)
        name = function.get("name")
        _validate_name(name, f"tool_calls[{index}].function.name")
        arguments = _normalize_history_arguments(
            function.get("arguments", _MISSING)
        )
        result.append(
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
        )
    return result


def _normalize_history_arguments(value: Any) -> str:
    if value is _MISSING or value is None:
        return "{}"
    if isinstance(value, str):
        if not value.strip():
            return "{}"
        try:
            parsed = _loads_limited(value)
        except (ValueError, RecursionError) as exc:
            raise ToolBridgeRequestError(
                "Tool call arguments must be valid JSON.",
                code="invalid_tool_history",
            ) from exc
        if not isinstance(parsed, dict):
            raise ToolBridgeRequestError(
                "Tool call arguments must encode a JSON object.",
                code="invalid_tool_history",
            )
        # Keep the exact provider string, including key order and whitespace.
        return value
    if isinstance(value, dict):
        try:
            _check_loaded_json(value)
            return _json(value)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ToolBridgeRequestError(
                "Tool call arguments must be JSON-safe object data.",
                code="invalid_tool_history",
            ) from exc
    raise ToolBridgeRequestError(
        "Tool call arguments must be a JSON string or object.",
        code="invalid_tool_history",
    )


def _parse_envelope(raw: dict[str, Any]) -> _ToolEnvelope:
    allowed = {"type", "tool_calls", "content"}
    if set(raw) - allowed:
        raise ToolBridgeResponseError(
            "The tool-call envelope contains unknown fields.",
            code="invalid_tool_response",
        )
    calls = raw.get("tool_calls")
    if not isinstance(calls, list):
        raise ToolBridgeResponseError(
            "The tool-call envelope must contain a tool_calls list.",
            code="invalid_tool_response",
        )
    if len(calls) > _MAX_PARALLEL_CALLS:
        raise ToolBridgeResponseError(
            f"The model returned more than {_MAX_PARALLEL_CALLS} tool calls.",
            code="too_many_tool_calls",
        )
    normalized_calls: list[dict[str, Any]] = []
    for call in calls:
        if not isinstance(call, dict):
            raise ToolBridgeResponseError(
                "Each tool call must be an object.",
                code="invalid_tool_response",
            )
        if "function" in call:
            function = call.get("function")
            if (
                not isinstance(function, dict)
                or not set(call) <= {"id", "type", "function"}
                or call.get("type") not in {None, "function"}
                or "name" not in function
                or not set(function) <= {"name", "arguments"}
            ):
                raise ToolBridgeResponseError(
                    "Each tool call must contain a name and arguments.",
                    code="invalid_tool_response",
                )
            name, arguments = function.get("name"), function.get("arguments")
        else:
            if (
                "name" not in call
                or not set(call) <= {"id", "name", "arguments"}
            ):
                raise ToolBridgeResponseError(
                    "Each tool call must contain exactly name and arguments.",
                    code="invalid_tool_response",
                )
            name, arguments = call.get("name"), call.get("arguments")
        if not isinstance(name, str):
            raise ToolBridgeResponseError(
                "Each tool call name must be a string.",
                code="invalid_tool_response",
            )
        if isinstance(arguments, dict):
            try:
                _check_loaded_json(arguments)
                arguments = _json(arguments)
            except (TypeError, ValueError, RecursionError) as exc:
                raise ToolBridgeResponseError(
                    "Tool call arguments must be JSON-safe object data.",
                    code="invalid_tool_response",
                ) from exc
        elif arguments is None:
            arguments = "{}"
        elif not isinstance(arguments, str):
            raise ToolBridgeResponseError(
                "Each tool call arguments value must be a string or object.",
                code="invalid_tool_response",
            )
        normalized_calls.append({"name": name, "arguments": arguments})
    raw = {**raw, "tool_calls": normalized_calls}
    try:
        return _ToolEnvelope.model_validate(raw)
    except ValidationError as exc:
        raise ToolBridgeResponseError(
            "The tool-call envelope is malformed.",
            code="invalid_tool_response",
        ) from exc


def _validate_model_calls(calls: list[_FunctionCall]) -> list[_FunctionCall]:
    validated: list[_FunctionCall] = []
    for call in calls:
        if not _NAME_PATTERN.fullmatch(call.name):
            raise ToolBridgeResponseError(
                f"The model returned an invalid tool name: {call.name!r}.",
                code="invalid_tool_response",
            )
        try:
            parsed = _loads_limited(call.arguments)
        except (ValueError, RecursionError) as exc:
            repaired = _repair_arguments_json(call.arguments)
            if repaired is None:
                raise ToolBridgeResponseError(
                    f"Arguments for {call.name!r} are not valid JSON.",
                    code="invalid_tool_arguments",
                ) from exc
            call = call.model_copy(update={"arguments": repaired})
            parsed = _loads_limited(repaired)
        if isinstance(parsed, str):
            repaired = _repair_arguments_json(call.arguments)
            if repaired is None:
                raise ToolBridgeResponseError(
                    f"Arguments for {call.name!r} must encode a JSON object.",
                    code="invalid_tool_arguments",
                )
            call = call.model_copy(update={"arguments": repaired})
            parsed = _loads_limited(repaired)
        if not isinstance(parsed, dict):
            raise ToolBridgeResponseError(
                f"Arguments for {call.name!r} must encode a JSON object.",
                code="invalid_tool_arguments",
            )
        validated.append(call)
    return validated


def _sanitize_json_text(value: str) -> str:
    """Repair narrow, common model-JSON syntax slips without changing data.

    Only trailing commas outside strings and raw control characters inside
    strings are normalized.  Invalid structure, comments, single quotes and
    unknown tokens are left untouched so strict validation still rejects them.
    """
    output: list[str] = []
    in_string = False
    escape = False
    index = 0
    while index < len(value):
        character = value[index]
        if in_string:
            if escape:
                output.append(character)
                escape = False
            elif character == "\\":
                output.append(character)
                escape = True
            elif character == '"':
                output.append(character)
                in_string = False
            elif character == "\n":
                output.append("\\n")
            elif character == "\r":
                output.append("\\r")
            elif character == "\t":
                output.append("\\t")
            elif ord(character) < 0x20:
                output.append(f"\\u{ord(character):04x}")
            else:
                output.append(character)
        else:
            if character == '"':
                output.append(character)
                in_string = True
            elif character == ",":
                look = index + 1
                while look < len(value) and value[look] in " \t\r\n":
                    look += 1
                if look < len(value) and value[look] in "}]":
                    pass
                else:
                    output.append(character)
            else:
                output.append(character)
        index += 1
    return "".join(output)


def _repair_arguments_json(value: str) -> str | None:
    """Repair narrow JSON-object slips in a tool arguments string.

    Returns canonical JSON text for a repaired object, or ``None`` when the
    value is not a repairable JSON object.  Already valid objects are handled
    by the caller and keep their original string.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    candidate = value.strip()
    if candidate.startswith("```") and candidate.endswith("```"):
        lines = candidate.splitlines()
        if len(lines) >= 3:
            candidate = "\n".join(lines[1:-1]).strip()
    # A model sometimes double-encodes arguments as a JSON string.
    for _ in range(3):
        if not candidate.startswith("{"):
            try:
                decoded = json.loads(candidate, parse_constant=_reject_json_constant)
            except (ValueError, RecursionError):
                decoded = None
            if isinstance(decoded, str) and decoded.strip():
                candidate = decoded.strip()
                continue
            return None
        sanitized = _sanitize_json_text(candidate)
        try:
            parsed = json.loads(sanitized, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            return None
        if isinstance(parsed, dict):
            try:
                _check_loaded_json(parsed)
                return _json(parsed)
            except (TypeError, ValueError, RecursionError):
                return None
        if isinstance(parsed, str) and parsed.strip():
            candidate = parsed.strip()
            continue
        return None
    return None


def _decode_tool_envelope(candidate: str) -> dict[str, Any] | None:
    """Decode only explicit tool-call envelopes with narrow repair support."""
    value: Any = candidate
    layers = 0
    while isinstance(value, str):
        if layers >= 4:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        try:
            decoded = json.loads(
                stripped, parse_constant=_reject_json_constant
            )
        except (ValueError, RecursionError):
            if not stripped.startswith("{"):
                return None
            decoded = _repair_explicit_envelope(stripped)
            if decoded is None:
                return None
        if isinstance(decoded, str) and decoded.strip() == stripped:
            return None
        value = decoded
        layers += 1

    if not isinstance(value, dict) or value.get("type") != "tool_calls":
        return None
    return _normalize_response_envelope(value)


def _repair_explicit_envelope(value: str) -> dict[str, Any] | None:
    if '"type"' not in value or '"tool_calls"' not in value:
        return None
    repaired = _sanitize_json_text(value)
    try:
        decoded = json.loads(
            repaired, parse_constant=_reject_json_constant
        )
    except (ValueError, RecursionError):
        return None
    if not isinstance(decoded, dict) or decoded.get("type") != "tool_calls":
        return None
    return decoded


def _normalize_response_envelope(raw: dict[str, Any]) -> dict[str, Any]:
    normalized = copy.deepcopy(raw)
    calls = normalized.get("tool_calls")
    if not isinstance(calls, list):
        return normalized
    for call in calls:
        if not isinstance(call, dict) or isinstance(call.get("function"), dict):
            continue
        arguments = call.get("arguments")
        if isinstance(arguments, dict):
            try:
                _check_loaded_json(arguments)
                call["arguments"] = _json(arguments)
            except (TypeError, ValueError, RecursionError):
                continue
        elif arguments is None and "arguments" in call:
            call["arguments"] = "{}"
        elif "arguments" not in call:
            call["arguments"] = "{}"
    return normalized


def _decode_arguments(value: str) -> dict[str, Any]:
    try:
        parsed = _loads_limited(value)
    except (ValueError, RecursionError) as exc:
        raise ToolBridgeResponseError(
            "Tool arguments are not valid JSON.",
            code="invalid_tool_arguments",
        ) from exc
    if not isinstance(parsed, dict):
        raise ToolBridgeResponseError(
            "Tool arguments must encode a JSON object.",
            code="invalid_tool_arguments",
        )
    return parsed


def _loads_limited(value: str) -> Any:
    if not value.strip():
        raise ValueError("empty JSON")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("invalid UTF-8") from exc
    if len(encoded) > _MAX_ARGUMENT_BYTES:
        raise ValueError("JSON arguments are too large")
    try:
        parsed = json.loads(value, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid JSON") from exc
    _check_loaded_json(parsed)
    return parsed


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def _check_json_depth(value: Any, depth: int = 0) -> None:
    if depth > _MAX_ARGUMENT_DEPTH:
        raise ValueError(
            "JSON value exceeds the maximum nesting depth"
        )
    if isinstance(value, dict):
        for item in value.values():
            _check_json_depth(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_json_depth(item, depth + 1)


def _check_loaded_json(value: Any) -> None:
    _check_json_depth(value)
    try:
        _json(value)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("JSON value cannot be serialized safely") from exc


def _new_call_id() -> str:
    return f"call_{uuid.uuid4().hex}"


def _message_field(
    message: ChatMessage, extras: dict[str, Any], name: str
) -> Any:
    return extras[name] if name in extras else getattr(message, name, None)


def _json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
