from __future__ import annotations

import json

import pytest

from javis.agent.model.openai.openai_chat import OpenAIChat
from javis.agent.model.proto import (
    BlockEnd,
    BlockStart,
    FinishChunk,
    FinishReason,
    ReasoningBlock,
    ReasoningDelta,
    TextBlock,
    TextDelta,
    TokenUsage,
    ToolCallBlock,
    ToolCallDelta,
    ToolResultBlock,
    UsageChunk,
)
from javis.agent.model.request import Message, ModelRequest
from javis.agent.model.transport import ServerSentEvent


def _sse(payload: dict) -> ServerSentEvent:
    return ServerSentEvent(data=json.dumps(payload))


def _request(*messages: Message) -> ModelRequest:
    return ModelRequest(messages=list(messages))


class FakeSyncTransport:
    def __init__(self, events: list[ServerSentEvent]) -> None:
        self.events = events
        self.body: dict | None = None

    def stream(self, _url, _headers, body):
        self.body = body
        yield from self.events


class FakeAsyncTransport:
    def __init__(self, events: list[ServerSentEvent]) -> None:
        self.events = events
        self.body: dict | None = None

    async def astream(self, _url, _headers, body):
        self.body = body
        for event in self.events:
            yield event


def test_body_serializes_complete_multi_turn_history() -> None:
    model = OpenAIChat(model="test-model", api_key="test")
    request = ModelRequest(
        messages=[
            Message.system("be concise"),
            Message.user("hello"),
            Message.assistant("hi"),
            Message.user("what did I say?"),
        ],
        temperature=0.2,
        max_tokens=128,
        stop=["END"],
        extra={"top_p": 0.9},
    )

    body = model._body(request)

    assert body["messages"] == [
        {"role": "system", "content": "be concise"},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
        {"role": "user", "content": "what did I say?"},
    ]
    assert body["temperature"] == 0.2
    assert body["max_tokens"] == 128
    assert body["stop"] == ["END"]
    assert body["top_p"] == 0.9
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}


def test_body_serializes_tool_definitions_calls_and_results() -> None:
    model = OpenAIChat(model="test-model", api_key="test")
    request = ModelRequest(
        messages=[
            Message.user("use echo"),
            Message(
                role="assistant",
                content=[
                    TextBlock(text="checking"),
                    ToolCallBlock(id="call_1", name="echo", arguments='{"text":"hi"}'),
                ],
            ),
            Message(
                role="tool",
                content=[ToolResultBlock(tool_call_id="call_1", content="hi")],
            ),
        ],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "echo",
                    "description": "Return the supplied text.",
                    "parameters": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                    },
                },
            }
        ],
    )

    body = model._body(request)

    assert body["tools"] == request.tools
    assert body["messages"][1] == {
        "role": "assistant",
        "content": "checking",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "echo", "arguments": '{"text":"hi"}'},
            }
        ],
    }
    assert body["messages"][2] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": "hi",
    }


def test_headers_merge_custom_values_without_using_extra_body() -> None:
    model = OpenAIChat(
        model="test-model",
        api_key="test",
        headers={"X-Test": "yes"},
        extra_body={"top_p": 0.5},
    )

    headers = model._headers()

    assert headers["X-Test"] == "yes"
    assert "top_p" not in headers


def test_invoke_stream_emits_block_boundaries_and_combined_content() -> None:
    transport = FakeSyncTransport(
        [
            _sse(
                {
                    "choices": [
                        {
                            "delta": {"reasoning_content": "think"},
                            "index": 0,
                            "finish_reason": None,
                        }
                    ]
                }
            ),
            _sse(
                {
                    "choices": [
                        {
                            "delta": {"content": "hello"},
                            "index": 0,
                            "finish_reason": None,
                        }
                    ]
                }
            ),
            _sse(
                {
                    "choices": [
                        {
                            "delta": {"content": " world"},
                            "index": 0,
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 3,
                        "prompt_tokens_details": {"cached_tokens": 4},
                    },
                }
            ),
            ServerSentEvent(data="[DONE]"),
        ]
    )
    model = OpenAIChat(model="test-model", api_key="test")
    model._transport = transport

    chunks = list(model.invoke_stream(_request(Message.user("hello"))))

    assert chunks == [
        BlockStart(index=0, block_type="reasoning"),
        ReasoningDelta(index=0, text="think"),
        BlockEnd(index=0, block=ReasoningBlock(text="think")),
        BlockStart(index=1, block_type="text"),
        TextDelta(index=1, text="hello"),
        TextDelta(index=1, text=" world"),
        BlockEnd(index=1, block=TextBlock(text="hello world")),
        UsageChunk(
            usage=TokenUsage(
                input_tokens=6,
                output_tokens=3,
                cache_read_tokens=4,
            )
        ),
        FinishChunk(reason=FinishReason(kind="stop"), raw_reason="stop"),
    ]
    assert transport.body is not None
    assert transport.body["stream_options"] == {"include_usage": True}


def test_invoke_stream_aggregates_multiple_tool_calls_across_events() -> None:
    transport = FakeSyncTransport(
        [
            _sse(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 2,
                                        "id": "call_lookup",
                                        "function": {
                                            "name": "lookup",
                                            "arguments": '{"query":',
                                        },
                                    },
                                    {
                                        "index": 4,
                                        "id": "call_echo",
                                        "function": {
                                            "name": "echo",
                                            "arguments": '{"text":"hi"}',
                                        },
                                    },
                                ]
                            },
                            "index": 0,
                            "finish_reason": None,
                        }
                    ]
                }
            ),
            _sse(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 2,
                                        "function": {"arguments": '"x"}'},
                                    }
                                ]
                            },
                            "index": 0,
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
            ),
        ]
    )
    model = OpenAIChat(model="test-model", api_key="test")
    model._transport = transport

    chunks = list(model.invoke_stream(_request(Message.user("use tools"))))

    assert chunks == [
        BlockStart(index=0, block_type="tool-call"),
        ToolCallDelta(
            index=0,
            id="call_lookup",
            name="lookup",
            arguments_delta='{"query":',
        ),
        BlockStart(index=1, block_type="tool-call"),
        ToolCallDelta(
            index=1,
            id="call_echo",
            name="echo",
            arguments_delta='{"text":"hi"}',
        ),
        ToolCallDelta(index=0, id="", name=None, arguments_delta='"x"}'),
        BlockEnd(
            index=0,
            block=ToolCallBlock(
                id="call_lookup",
                name="lookup",
                arguments='{"query":"x"}',
            ),
        ),
        BlockEnd(
            index=1,
            block=ToolCallBlock(
                id="call_echo",
                name="echo",
                arguments='{"text":"hi"}',
            ),
        ),
        FinishChunk(reason=FinishReason(kind="tool_calls"), raw_reason="tool_calls"),
    ]


@pytest.mark.parametrize(
    ("wire_reason", "expected_kind"),
    [
        ("length", "max_tokens"),
        ("tool_calls", "tool_calls"),
        ("content_filter", "stop"),
    ],
)
def test_translate_maps_finish_reasons(wire_reason: str, expected_kind: str) -> None:
    model = OpenAIChat(model="test-model", api_key="test")
    model._transport = FakeSyncTransport(
        [
            _sse(
                {
                    "choices": [
                        {
                            "delta": {},
                            "index": 0,
                            "finish_reason": wire_reason,
                        }
                    ]
                }
            )
        ]
    )

    chunks = list(model.invoke_stream(_request(Message.user("hello"))))

    assert chunks[-1] == FinishChunk(
        reason=FinishReason(kind=expected_kind),
        raw_reason=wire_reason,
    )


def test_invoke_collects_stream_into_model_response() -> None:
    model = OpenAIChat(model="test-model", api_key="test")
    model._transport = FakeSyncTransport(
        [
            _sse(
                {
                    "choices": [
                        {
                            "delta": {"content": "hello"},
                            "index": 0,
                            "finish_reason": "stop",
                        }
                    ]
                }
            )
        ]
    )

    response = model.invoke(_request(Message.user("hello")))

    assert response.blocks == [TextBlock(text="hello")]
    assert response.finish_reason == FinishReason(kind="stop")


async def test_ainvoke_stream_and_ainvoke_use_async_transport() -> None:
    model = OpenAIChat(model="test-model", api_key="test")
    model._transport = FakeAsyncTransport(
        [
            _sse(
                {
                    "choices": [
                        {
                            "delta": {"content": "hello"},
                            "index": 0,
                            "finish_reason": "stop",
                        }
                    ]
                }
            )
        ]
    )

    chunks = [chunk async for chunk in model.ainvoke_stream(_request(Message.user("hello")))]

    assert [type(chunk) for chunk in chunks] == [
        BlockStart,
        TextDelta,
        BlockEnd,
        FinishChunk,
    ]

    model._transport = FakeAsyncTransport(
        [
            _sse(
                {
                    "choices": [
                        {
                            "delta": {"content": "async"},
                            "index": 0,
                            "finish_reason": "stop",
                        }
                    ]
                }
            )
        ]
    )
    response = await model.ainvoke(_request(Message.user("hello")))

    assert response.blocks == [TextBlock(text="async")]
    assert response.finish_reason == FinishReason(kind="stop")


async def test_ainvoke_stream_skips_done_marker() -> None:
    model = OpenAIChat(model="test-model", api_key="test")
    model._transport = FakeAsyncTransport(
        [
            _sse(
                {
                    "choices": [
                        {
                            "delta": {"content": "hello"},
                            "index": 0,
                            "finish_reason": None,
                        }
                    ]
                }
            ),
            _sse(
                {
                    "choices": [
                        {
                            "delta": {},
                            "index": 0,
                            "finish_reason": "stop",
                        }
                    ]
                }
            ),
            ServerSentEvent(data="[DONE]"),
        ]
    )

    chunks = [chunk async for chunk in model.ainvoke_stream(_request(Message.user("hello")))]

    assert chunks[-1] == FinishChunk(reason=FinishReason(kind="stop"), raw_reason="stop")


def test_usage_after_finish_is_emitted_before_terminal_finish_chunk() -> None:
    model = OpenAIChat(model="test-model", api_key="test")
    model._transport = FakeSyncTransport(
        [
            _sse(
                {
                    "choices": [
                        {
                            "delta": {"content": "hello"},
                            "index": 0,
                            "finish_reason": "stop",
                        }
                    ]
                }
            ),
            _sse(
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 8,
                        "completion_tokens": 2,
                        "prompt_tokens_details": {"cached_tokens": 3},
                    },
                }
            ),
            ServerSentEvent(data="[DONE]"),
        ]
    )

    chunks = list(model.invoke_stream(_request(Message.user("hello"))))

    assert chunks[-2:] == [
        UsageChunk(
            usage=TokenUsage(
                input_tokens=5,
                output_tokens=2,
                cache_read_tokens=3,
            )
        ),
        FinishChunk(reason=FinishReason(kind="stop"), raw_reason="stop"),
    ]


def test_invoke_stream_synthesizes_stop_when_stream_ends_without_finish() -> None:
    model = OpenAIChat(model="test-model", api_key="test")
    model._transport = FakeSyncTransport(
        [
            _sse(
                {
                    "choices": [
                        {
                            "delta": {"content": "hello"},
                            "index": 0,
                            "finish_reason": None,
                        }
                    ]
                }
            )
        ]
    )

    chunks = list(model.invoke_stream(_request(Message.user("hello"))))

    assert chunks[-1] == FinishChunk(reason=FinishReason(kind="stop"))
