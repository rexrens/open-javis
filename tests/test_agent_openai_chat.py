from __future__ import annotations

from javis.agent.model.openai.openai_chat import OpenAIChat
from javis.agent.model.proto import (
    FinishChunk,
    FinishReason,
    ReasoningBlock,
    TextBlock,
    ToolCallBlock,
)
from javis.agent.model.request import Message, ModelRequest
from javis.agent.model.response import ModelResponse


def test_model_response_properties_read_new_proto_blocks() -> None:
    response = ModelResponse(
        blocks=[
            ReasoningBlock(text="think"),
            TextBlock(text="answer"),
            ToolCallBlock(id="call_1", name="echo", arguments="{}"),
        ],
        finish_reason=FinishReason(kind="tool_calls"),
    )

    assert response.reasoning == "think"
    assert response.text == "answer"
    assert response.tool_calls == [
        ToolCallBlock(id="call_1", name="echo", arguments="{}")
    ]


def test_info_masks_api_key_and_keeps_configuration() -> None:
    model = OpenAIChat(
        model="test-model",
        api_key="sk-secret-value",
        base_url="https://example.test/v1",
        timeout=12,
        max_retries=2,
        headers={"X-Test": "yes"},
        extra_body={"top_p": 0.5},
    )

    info = model.info()

    assert info["api_key"] == "sk-s*******alue"
    assert info["model"] == "test-model"
    assert info["base_url"] == "https://example.test/v1"
    assert info["headers"] == {"X-Test": "yes"}
    assert info["extra_body"] == {"top_p": 0.5}


def test_body_does_not_mutate_request_or_model_extra() -> None:
    model = OpenAIChat(
        model="test-model",
        api_key="test",
        extra_body={"top_p": 0.7},
    )
    request = ModelRequest(
        messages=[Message.user("hello")],
        extra={"frequency_penalty": 0.1},
    )

    body = model._body(request)

    assert body["top_p"] == 0.7
    assert body["frequency_penalty"] == 0.1
    assert request.extra == {"frequency_penalty": 0.1}
    assert model.extra_body == {"top_p": 0.7}


def test_finish_reason_models_are_the_new_proto_types() -> None:
    finish = FinishChunk(reason=FinishReason(kind="stop"))

    assert finish.type == "finish"
    assert finish.reason.kind == "stop"
