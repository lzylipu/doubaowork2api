import json

import pytest

from doubao_work2api.accounts import AccountPool
from doubao_work2api.models import ChatCompletionRequest, ChatMessage
from doubao_work2api.native_sessions import history_groups
from doubao_work2api.service import ChatService

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "terminal",
            "description": "Run a shell command",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    }
]


async def make_service(tmp_path, replies):
    pool = AccountPool(tmp_path / "accounts")
    await pool.upsert({"id": "one", "cookies": {"sessionid": "synthetic-secret"}, "device_id": "d", "web_id": "w"})
    sent = []
    counter = {"n": 0}

    class Transport:
        async def stream(self, account, payload):
            sent.append((account.id, payload))
            index = counter["n"]
            counter["n"] += 1
            text = replies[min(index, len(replies) - 1)]
            for event in [
                {"_event": "SSE_ACK", "ack_client_meta": {"conversation_id": "native-one", "section_id": "section-one"}},
                {"_event": "CHUNK_DELTA", "text": text},
                {"_event": "SSE_REPLY_END", "end_type": 3},
            ]:
                yield event

    service = ChatService(pool, Transport(), model_key="unused", app_id="test", workspace_root=tmp_path)
    # Even with the experimental switch enabled, tool-calling turns must not
    # continue a native conversation (upstream 710020702).
    service.routing.configure({"native_sessions": True})
    return service, sent


def envelope(name="terminal", arguments='{"command":"ls"}'):
    return json.dumps({"type": "tool_calls", "tool_calls": [{"name": name, "arguments": arguments}]})


def prompt_text(payload):
    return payload["messages"][0]["content_block"][0]["content"]["text_block"]["text"]


async def test_tool_turn_always_creates_fresh_conversation_with_full_history(tmp_path):
    reply = "我来看一下目录。\n" + envelope()
    service, sent = await make_service(tmp_path, [reply, "看到文件了。"])
    first = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "ORIGINAL QUESTION"}]
    result = await service.complete(
        ChatCompletionRequest(messages=first, tools=TOOLS, session_id="s"),
        key_id="key-a",
    )
    assert sent[0][1]["option"]["need_create_conversation"] is True
    call = result["choices"][0]["message"]["tool_calls"][0]
    assert call["function"]["name"] == "terminal"

    history = first + [
        {"role": "assistant", "content": "我来看一下目录。", "reasoning_content": " ",
         "tool_calls": [{"id": call["id"], "type": "function", "function": call["function"]}]},
        {"role": "tool", "tool_call_id": call["id"], "content": '{"output":"a.txt"}'},
    ]
    second = await service.complete(
        ChatCompletionRequest(messages=history, tools=TOOLS, session_id="s"),
        key_id="key-a",
    )
    payload = sent[1][1]
    assert payload["option"]["need_create_conversation"] is True
    assert payload["client_meta"]["conversation_id"] == ""
    assert payload["client_meta"]["last_section_id"] == ""
    text = prompt_text(payload)
    assert "ORIGINAL QUESTION" in text
    assert "SYS" in text
    assert "a.txt" in text
    assert second["gateway_context"]["native_session_reused"] is False


async def test_tool_turn_with_split_assistant_history_also_starts_fresh(tmp_path):
    reply = "我来看一下目录。\n" + envelope()
    service, sent = await make_service(tmp_path, [reply, "done"])
    first = [{"role": "user", "content": "ORIGINAL"}]
    result = await service.complete(
        ChatCompletionRequest(messages=first, tools=TOOLS, session_id="s"),
        key_id="key-a",
    )
    call = result["choices"][0]["message"]["tool_calls"][0]
    history = first + [
        {"role": "assistant", "content": "我来看一下目录。"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": call["id"], "type": "function", "function": call["function"]}]},
        {"role": "tool", "tool_call_id": call["id"], "content": "ok"},
    ]
    await service.complete(
        ChatCompletionRequest(messages=history, tools=TOOLS, session_id="s"),
        key_id="key-a",
    )
    assert sent[1][1]["option"]["need_create_conversation"] is True


async def test_changed_tool_set_starts_new_native_conversation(tmp_path):
    service, sent = await make_service(tmp_path, ["plain", "plain"])
    first = [{"role": "user", "content": "hi"}]
    await service.complete(ChatCompletionRequest(messages=first, tools=TOOLS, session_id="s"), key_id="key-a")
    other_tools = [{"type": "function", "function": {"name": "other", "parameters": {"type": "object"}}}]
    history = first + [{"role": "assistant", "content": "plain"}, {"role": "user", "content": "next"}]
    await service.complete(ChatCompletionRequest(messages=history, tools=other_tools, session_id="s"), key_id="key-a")
    assert sent[1][1]["option"]["need_create_conversation"] is True


def test_history_groups_treat_combined_and_split_assistant_turn_alike():
    calls = [{"id": "call_1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]
    combined = [
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", content="looking", tool_calls=calls, reasoning_content=" "),
        ChatMessage(role="tool", tool_call_id="call_1", content="ok"),
    ]
    split = [
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", content="looking"),
        ChatMessage(role="assistant", content=None, tool_calls=calls),
        ChatMessage(role="tool", tool_call_id="call_1", content="ok"),
    ]
    assert history_groups(combined) == history_groups(split)


def test_tool_and_plain_requests_use_work_surface_without_sandbox(tmp_path):
    from doubao_work2api.protocol import upstream_payload

    def build(tools):
        request = ChatCompletionRequest(model="person-deepseek-v4-1-flash-261017",
            messages=[{"role": "user", "content": "hi"}], tools=tools)
        return upstream_payload(request, model_key="person-deepseek-v4-1-flash-261017",
            workspace=tmp_path, device_name="LINUX", app_id="1044603", device_id="device-1")

    for tools in (TOOLS, None):
        payload = build(tools)
        assert payload["option"]["agent_mode"] == 1
        assert payload["option"]["aggregate_params"]["agent_mode"] == "1"
        assert payload["ext"]["agent_mode"] == "1"
        assert payload["option"]["conversation_mode"] == 2
        assert "general_task_param" not in payload["option"]
        assert "general_task_param" not in payload["ext"]
        assert "agent_task_param" not in payload["option"]["conversation_init_ext"]
