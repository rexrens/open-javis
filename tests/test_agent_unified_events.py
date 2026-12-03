from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from javis.agent.agent.agent import BaseReactAgent
from javis.agent.model.model import Model
from javis.agent.model.proto import (
    FinishChunk,
    FinishReason,
    StreamChunk,
    TextBlock as ModelTextBlock,
    TextDelta,
    ToolCallBlock as ModelToolCallBlock,
    ToolCallDelta,
    ToolResultBlock as ModelToolResultBlock,
)
from javis.agent.model.request import Message, ModelRequest
from javis.agent.model.response import ModelResponse
from javis.agent.tools.base import BaseTool, ToolCallResult, ToolExecutionContext, ToolRegister
from javis.agent.type import (
    Message as SessionMessage,
    StepEndEvent,
    StepStartEvent,
    TextBlock,
    TextDeltaEvent,
    ToolCallBlock,
    ToolCallResultEvent,
    ToolCallStartEvent,
    ToolResultBlock,
    TurnEndEvent,
    TurnStartEvent,
    UserMessageEvent,
)


class ScriptedModel(Model):
    def __init__(self, rounds: list[list[StreamChunk]]) -> None:
        super().__init__(model="scripted")
        self.rounds = rounds
        self.requests: list[ModelRequest] = []

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        raise NotImplementedError

    async def ainvoke(self, request: ModelRequest) -> ModelResponse:
        raise NotImplementedError

    def invoke_stream(self, *args: Any, **kwargs: Any):
        raise NotImplementedError

    async def ainvoke_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        for chunk in self.rounds.pop(0):
            yield chunk


class EchoArgs(BaseModel):
    text: str


class EchoTool(BaseTool):
    name = "echo"
    description = "Echo text"
    args_schema = EchoArgs

    async def _run(
        self, context: ToolExecutionContext, args: BaseModel | None
    ) -> ToolCallResult:
        assert isinstance(args, EchoArgs)
        return ToolCallResult(output=args.text)


@pytest.mark.asyncio
async def test_agent_yields_the_same_events_it_persists(tmp_path: Path) -> None:
    model = ScriptedModel(
        [
            [
                TextDelta(index=0, text="hello"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ]
        ]
    )
    agent = BaseReactAgent(model=model, tools=ToolRegister(), workspace=tmp_path)

    events = [event async for event in agent.run("hi")]

    assert [type(event) for event in events] == [
        TurnStartEvent,
        UserMessageEvent,
        StepStartEvent,
        TextDeltaEvent,
        StepEndEvent,
        TurnEndEvent,
    ]
    assert events == list(agent._session.records)
    assert model.requests[0].messages == [Message.user("hi")]


@pytest.mark.asyncio
async def test_agent_uses_session_events_for_tool_history(tmp_path: Path) -> None:
    model = ScriptedModel(
        [
            [
                TextDelta(index=0, text="checking"),
                ToolCallDelta(
                    index=0,
                    id="call_1",
                    name="echo",
                    arguments_delta='{"text":"hi"}',
                ),
                FinishChunk(reason=FinishReason(kind="tool_calls")),
            ],
            [
                TextDelta(index=0, text="done"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ],
        ]
    )
    tools = ToolRegister(EchoTool())
    agent = BaseReactAgent(model=model, tools=tools, workspace=tmp_path)

    events = [event async for event in agent.run("use echo")]

    assert [type(event) for event in events] == [
        TurnStartEvent,
        UserMessageEvent,
        StepStartEvent,
        TextDeltaEvent,
        ToolCallStartEvent,
        ToolCallResultEvent,
        StepEndEvent,
        StepStartEvent,
        TextDeltaEvent,
        StepEndEvent,
        TurnEndEvent,
    ]
    assert events == list(agent._session.records)
    assert agent._session.messages() == [
        SessionMessage(role="user", content=(TextBlock(text="use echo"),)),
        SessionMessage(
            role="assistant",
            content=(
                TextBlock(text="checking"),
                ToolCallBlock(
                    call_id="call_1",
                    name="echo",
                    arguments={"text": "hi"},
                ),
            ),
        ),
        SessionMessage(
            role="tool",
            content=(
                ToolResultBlock(
                    call_id="call_1",
                    name="echo",
                    content="hi",
                ),
            ),
        ),
        SessionMessage(role="assistant", content=(TextBlock(text="done"),)),
    ]
    assert model.requests[1].messages == [
        Message.user("use echo"),
        Message(
            role="assistant",
            content=[
                ModelTextBlock(text="checking"),
                ModelToolCallBlock(
                    id="call_1",
                    name="echo",
                    arguments='{"text":"hi"}',
                ),
            ],
        ),
        Message(
            role="tool",
            content=[
                ModelToolResultBlock(
                    tool_call_id="call_1",
                    content="hi",
                    is_error=False,
                )
            ],
        ),
    ]
