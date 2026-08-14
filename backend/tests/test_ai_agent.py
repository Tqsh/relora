from __future__ import annotations

import json
from typing import AsyncIterator

import httpx
import pytest

from relora.ai import (
    AgentTool,
    AgentToolResult,
    AiProviderError,
    DeepSeekChatModel,
    OllamaChatModel,
    OpenAICompatibleChatModel,
)


TOOLS = [
    AgentTool(
        name="search_messages",
        description="Search Telegram messages",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    )
]


class FragmentedStream(httpx.AsyncByteStream):
    def __init__(self, value: bytes, fragment_size: int = 7) -> None:
        self.value = value
        self.fragment_size = fragment_size

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for offset in range(0, len(self.value), self.fragment_size):
            yield self.value[offset : offset + self.fragment_size]


def _sse(*payloads: dict[str, object]) -> bytes:
    values = [
        f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        for payload in payloads
    ]
    values.append("data: [DONE]\n\n")
    return "".join(values).encode()


async def test_deepseek_streams_fragmented_tools_and_replays_private_reasoning():
    requests: list[dict[str, object]] = []
    first_stream = _sse(
        {
            "choices": [
                {
                    "delta": {
                        "reasoning_content": "private reasoning one",
                        "content": "正在搜索相关消息。",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_",
                                "function": {
                                    "name": "search_",
                                    "arguments": '{"query":"',
                                },
                            }
                        ],
                    },
                    "finish_reason": None,
                }
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "1",
                                "function": {
                                    "name": "messages",
                                    "arguments": '发布计划"}',
                                },
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    )
    second_stream = _sse(
        {
            "choices": [
                {
                    "delta": {
                        "reasoning_content": "private reasoning two",
                        "content": "信息已足够，接下来整理回答。",
                    },
                    "finish_reason": "stop",
                }
            ]
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        assert body["thinking"] == {"type": "enabled"}
        assert body["reasoning_effort"] == "high"
        assert "temperature" not in body
        stream = first_stream if len(requests) == 1 else second_stream
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=FragmentedStream(stream),
        )

    model = DeepSeekChatModel(
        "secret-key", transport=httpx.MockTransport(handler)
    )
    conversation = model.new_agent_conversation("Find evidence.", "发布计划是什么？")

    events = [event async for event in model.stream_agent_turn(conversation, TOOLS)]
    first_turn = events[-1].turn_completed

    assert first_turn is not None
    assert first_turn.public_summary == "正在搜索相关消息。"
    assert first_turn.finish_reason == "tool_calls"
    assert first_turn.tool_calls[0].id == "call_1"
    assert first_turn.tool_calls[0].name == "search_messages"
    assert first_turn.tool_calls[0].arguments == {"query": "发布计划"}
    reasoning_event = next(event for event in events if event.reasoning_delta)
    assert "private reasoning one" not in repr(reasoning_event)
    assert "private reasoning one" not in json.dumps(
        reasoning_event.public_payload(), ensure_ascii=False
    )
    assert "private reasoning one" not in repr(conversation)

    conversation.add_tool_results(
        [
            AgentToolResult(
                tool_call_id="call_1",
                name="search_messages",
                content='{"messages":[{"text":"Friday"}]}',
            )
        ]
    )
    second_turn = await model.agent_turn(conversation, TOOLS)

    assert second_turn.tool_calls == []
    assert second_turn.finish_reason == "stop"
    replay = requests[1]["messages"]
    assert isinstance(replay, list)
    assistant = next(
        message for message in replay if message.get("role") == "assistant"
    )
    tool_result = next(message for message in replay if message.get("role") == "tool")
    assert assistant["reasoning_content"] == "private reasoning one"
    assert assistant["content"] == "正在搜索相关消息。"
    assert tool_result["tool_call_id"] == "call_1"


async def test_openai_compatible_falls_back_to_json_actions_and_stays_in_that_mode():
    requests: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if body.get("tools"):
            return httpx.Response(400, json={"error": "tools unsupported"})
        if len(requests) == 2:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "public_summary": "先搜索匹配消息。",
                                        "tool_calls": [
                                            {
                                                "id": "fallback-1",
                                                "name": "search_messages",
                                                "arguments": {"query": "alpha"},
                                            }
                                        ],
                                        "finish_reason": "tool_calls",
                                    }
                                )
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "public_summary": "检索完成。",
                                    "tool_calls": [],
                                    "finish_reason": "stop",
                                }
                            )
                        }
                    }
                ]
            },
        )

    model = OpenAICompatibleChatModel(
        "http://provider.test/v1",
        "model",
        transport=httpx.MockTransport(handler),
    )
    conversation = model.new_agent_conversation("system", "question")

    first = await model.agent_turn(conversation, TOOLS)
    assert first.public_summary == "先搜索匹配消息。"
    assert first.tool_calls[0].arguments == {"query": "alpha"}
    conversation.add_tool_results(
        [AgentToolResult("fallback-1", "search_messages", "result")]
    )
    second = await model.agent_turn(conversation, TOOLS)

    assert second.finish_reason == "stop"
    assert len(requests) == 3
    assert "tools" in requests[0]
    assert "tools" not in requests[1]
    assert "tools" not in requests[2]
    assert "<untrusted_tool_result" in json.dumps(requests[2], ensure_ascii=False)


async def test_json_action_fallback_retries_without_response_format():
    requests: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if body.get("tools") or body.get("response_format"):
            return httpx.Response(400, json={"error": "unsupported"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"public_summary":"完成","tool_calls":[]}'
                        }
                    }
                ]
            },
        )

    model = OpenAICompatibleChatModel(
        "http://provider.test/v1",
        "model",
        transport=httpx.MockTransport(handler),
    )

    turn = await model.agent_turn(
        model.new_agent_conversation("system", "question"), TOOLS
    )

    assert turn.finish_reason == "stop"
    assert len(requests) == 3
    assert "response_format" not in requests[-1]


async def test_ollama_native_ndjson_supports_thinking_tools_and_replay():
    requests: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/chat"
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            chunks = [
                {
                    "message": {
                        "thinking": "ollama private thought",
                        "content": "正在查询。",
                    },
                    "done": False,
                },
                {
                    "message": {
                        "tool_calls": [
                            {
                                "function": {
                                    "name": "search_messages",
                                    "arguments": {"query": "beta"},
                                }
                            }
                        ]
                    },
                    "done": True,
                    "done_reason": "stop",
                },
            ]
        else:
            chunks = [
                {
                    "message": {"content": "资料已足够。"},
                    "done": True,
                    "done_reason": "stop",
                }
            ]
        content = "".join(json.dumps(chunk) + "\n" for chunk in chunks).encode()
        return httpx.Response(200, stream=FragmentedStream(content, 5))

    model = OllamaChatModel(
        "http://ollama.test",
        "qwen3",
        transport=httpx.MockTransport(handler),
    )
    conversation = model.new_agent_conversation("system", "question")

    first = await model.agent_turn(conversation, TOOLS)
    assert first.public_summary == "正在查询。"
    assert first.tool_calls[0].id.startswith("call_")
    assert requests[0]["think"] is True
    call = first.tool_calls[0]
    conversation.add_tool_results(
        [AgentToolResult(call.id, call.name, '{"count":1}')]
    )
    second = await model.agent_turn(conversation, TOOLS)

    assert second.tool_calls == []
    assistant = next(
        message
        for message in requests[1]["messages"]
        if message.get("role") == "assistant"
    )
    tool_result = next(
        message
        for message in requests[1]["messages"]
        if message.get("role") == "tool"
    )
    assert assistant["thinking"] == "ollama private thought"
    assert tool_result["tool_name"] == "search_messages"


async def test_ollama_falls_back_to_openai_compatible_endpoint():
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/api/chat":
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(
                {
                    "choices": [
                        {
                            "delta": {"content": "可以开始整理。"},
                            "finish_reason": "stop",
                        }
                    ]
                }
            ),
        )

    model = OllamaChatModel(
        "http://ollama.test",
        "qwen3",
        transport=httpx.MockTransport(handler),
    )

    turn = await model.agent_turn(
        model.new_agent_conversation("system", "question"), TOOLS
    )

    assert turn.finish_reason == "stop"
    assert paths == ["/api/chat", "/v1/chat/completions"]


async def test_render_streams_real_chunks_and_complete_response_fallback():
    stream_model = OpenAICompatibleChatModel(
        "http://provider.test/v1",
        "model",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=FragmentedStream(
                    _sse(
                        {
                            "choices": [
                                {
                                    "delta": {"content": "第一段"},
                                    "finish_reason": None,
                                }
                            ]
                        },
                        {
                            "choices": [
                                {
                                    "delta": {"content": "第二段"},
                                    "finish_reason": "stop",
                                }
                            ]
                        },
                    )
                ),
            )
        ),
    )
    assert await stream_model.render("system", "user") == "第一段第二段"

    requests: list[dict[str, object]] = []

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if body["stream"]:
            return httpx.Response(400, json={"error": "stream unsupported"})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "完整回答"}}]},
        )

    fallback_model = OpenAICompatibleChatModel(
        "http://provider.test/v1",
        "model",
        transport=httpx.MockTransport(fallback_handler),
    )
    events = [
        event async for event in fallback_model.stream_render("system", "user")
    ]

    assert events[0].content_delta == "完整回答"
    assert events[-1].turn_completed is not None
    assert events[-1].turn_completed.finish_reason == "streaming_unavailable"
    assert [request["stream"] for request in requests] == [True, False]


async def test_invalid_streamed_tool_arguments_are_a_safe_provider_error():
    response = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=_sse(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call-bad",
                                    "function": {
                                        "name": "search_messages",
                                        "arguments": "not-json",
                                    },
                                }
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            }
        ),
    )
    model = OpenAICompatibleChatModel(
        "http://provider.test/v1",
        "model",
        transport=httpx.MockTransport(lambda _request: response),
    )
    conversation = model.new_agent_conversation("system", "user")

    events = [event async for event in model.stream_agent_turn(conversation, TOOLS)]

    assert events[-1].provider_error is not None
    assert events[-1].provider_error.code == "invalid_response"
    assert "not-json" not in str(events[-1].provider_error)
    with pytest.raises(AiProviderError):
        await model.agent_turn(
            model.new_agent_conversation("system", "user"), TOOLS
        )
