from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from javis.agent.agent.agent import BaseReactAgent
from javis.agent.context.session.session_bak import Session
from javis.agent.context.session.storage import LocalJSONLStorage
from javis.agent.model.model import Model
from javis.agent.model.proto import (
    FinishChunk,
    FinishReason,
    ReasoningDelta,
    StreamChunk,
    TextDelta,
    TokenUsage,
    ToolCallBlock as ModelToolCallBlock,
    ToolCallDelta,
    ToolResultBlock as ModelToolResultBlock,
    UsageChunk,
)
from javis.agent.model.request import Message, ModelRequest
from javis.agent.model.response import ModelResponse
from javis.agent.tools.base import BaseTool, ToolCallResult, ToolExecutionContext, ToolRegister
from javis.agent.type import (
    Message as SessionMessage,
    ReasoningBlock,
    ReasoningDeltaEvent,
    ReasoningEndEvent,
    ReasoningStartEvent,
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

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Iterator[StreamChunk]:
        raise NotImplementedError

    async def ainvoke_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        for chunk in self.rounds.pop(0):
            yield chunk


class EchoArgs(BaseModel):
    text: str


class EmptyArgs(BaseModel):
    pass


class EchoTool(BaseTool):
    name = "echo"
    description = "Return the supplied text."
    args_schema = EchoArgs

    def __init__(self) -> None:
        self.contexts: list[ToolExecutionContext] = []

    async def _run(
        self,
        context: ToolExecutionContext,
        args: BaseModel | None,
    ) -> ToolCallResult:
        assert isinstance(args, EchoArgs)
        self.contexts.append(context)
        return ToolCallResult(output=args.text)


class ExplodingTool(BaseTool):
    name = "explode"
    description = "Raise an exception."
    args_schema = EmptyArgs

    async def _run(
        self,
        context: ToolExecutionContext,
        args: BaseModel | None,
    ) -> ToolCallResult:
        raise RuntimeError("tool exploded")


class ErrorResultTool(BaseTool):
    name = "fail"
    description = "Return an error result."
    args_schema = EmptyArgs

    async def _run(
        self,
        context: ToolExecutionContext,
        args: BaseModel | None,
    ) -> ToolCallResult:
        return ToolCallResult(output="invalid input", is_error=True)


@pytest.mark.asyncio
async def test_run_without_tool_calls_uses_one_step_and_records_session_messages(
    tmp_path: Path,
) -> None:
    model = ScriptedModel(
        [[TextDelta(index=0, text="hello"), FinishChunk(reason=FinishReason(kind="stop"))]]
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
    stored = Session.open(agent._session.storage, agent._session.id)
    assert stored.messages() == [
        SessionMessage(role="user", content=(TextBlock(text="hi"),)),
        SessionMessage(role="assistant", content=(TextBlock(text="hello"),)),
    ]


@pytest.mark.asyncio
async def test_model_requests_use_session_messages_as_context(tmp_path: Path) -> None:
    model = ScriptedModel(
        [[TextDelta(index=0, text="continued"), FinishChunk(reason=FinishReason(kind="stop"))]]
    )
    agent = BaseReactAgent(model=model, tools=ToolRegister(), workspace=tmp_path)
    agent._session.add_user_message((TextBlock(text="earlier context"),))

    _ = [event async for event in agent.run("next prompt")]

    assert model.requests[0].messages == [
        Message.user("earlier context"),
        Message.user("next prompt"),
    ]


@pytest.mark.asyncio
async def test_run_executes_multiple_tools_and_uses_another_step(tmp_path: Path) -> None:
    model = ScriptedModel(
        [
            [
                TextDelta(index=0, text="checking"),
                ToolCallDelta(index=0, id="call_1", name="echo", arguments_delta='{"text":'),
                ToolCallDelta(index=1, id="call_2", name="echo", arguments_delta='{"text":'),
                ToolCallDelta(index=0, id="", arguments_delta='"hi"}'),
                ToolCallDelta(index=1, id="", arguments_delta='"bye"}'),
                FinishChunk(reason=FinishReason(kind="tool_calls")),
            ],
            [TextDelta(index=0, text="done"), FinishChunk(reason=FinishReason(kind="stop"))],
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
        ToolCallStartEvent,
        ToolCallResultEvent,
        StepEndEvent,
        StepStartEvent,
        TextDeltaEvent,
        StepEndEvent,
        TurnEndEvent,
    ]
    assert [
        (event.call_id, event.name, event.arguments)
        for event in events
        if isinstance(event, ToolCallStartEvent)
    ] == [
        ("call_1", "echo", {"text": "hi"}),
        ("call_2", "echo", {"text": "bye"}),
    ]
    assert model.requests[1].messages == [
        Message.user("use echo"),
        Message(
            role="assistant",
            content=[
                TextBlock(text="checking"),
                ModelToolCallBlock(id="call_1", name="echo", arguments='{"text":"hi"}'),
                ModelToolCallBlock(id="call_2", name="echo", arguments='{"text":"bye"}'),
            ],
        ),
        Message(
            role="tool",
            content=[
                ModelToolResultBlock(tool_call_id="call_1", content="hi", is_error=False)
            ],
        ),
        Message(
            role="tool",
            content=[
                ModelToolResultBlock(tool_call_id="call_2", content="bye", is_error=False)
            ],
        ),
    ]
    stored_assistant = agent._session.messages()[1]
    assert [block for block in stored_assistant.content if isinstance(block, ToolCallBlock)] == [
        ToolCallBlock(call_id="call_1", name="echo", arguments={"text": "hi"}),
        ToolCallBlock(call_id="call_2", name="echo", arguments={"text": "bye"}),
    ]
    assert len([message for message in agent._session.messages() if message.role == "tool"]) == 2


@pytest.mark.asyncio
async def test_run_maps_workspace_reasoning_and_token_usage(tmp_path: Path) -> None:
    model = ScriptedModel(
        [
            [
                ReasoningDelta(index=0, text="think"),
                TextDelta(index=1, text="answer"),
                UsageChunk(
                    usage=TokenUsage(input_tokens=3, output_tokens=2, cache_read_tokens=4)
                ),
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
        ReasoningStartEvent,
        ReasoningDeltaEvent,
        ReasoningEndEvent,
        TextDeltaEvent,
        StepEndEvent,
        TurnEndEvent,
    ]
    reasoning_event = next(event for event in events if isinstance(event, ReasoningDeltaEvent))
    assert reasoning_event.text == "think"
    assert agent.tokens == 9
    assert agent._cwd == tmp_path
    assert agent._session.messages()[1] == SessionMessage(
        role="assistant",
        content=(ReasoningBlock(text="think"), TextBlock(text="answer")),
    )


@pytest.mark.parametrize(
    ("tool", "expected_error"),
    [
        (ExplodingTool(), "RuntimeError: tool exploded"),
        (ErrorResultTool(), "invalid input"),
    ],
)
@pytest.mark.asyncio
async def test_run_reports_tool_error_and_continues_to_next_step(
    tool: BaseTool,
    expected_error: str,
    tmp_path: Path,
) -> None:
    model = ScriptedModel(
        [
            [
                ToolCallDelta(index=0, id="call_1", name=tool.name, arguments_delta="{}"),
                FinishChunk(reason=FinishReason(kind="tool_calls")),
            ],
            [TextDelta(index=0, text="recovered"), FinishChunk(reason=FinishReason(kind="stop"))],
        ]
    )
    agent = BaseReactAgent(model=model, tools=ToolRegister(tool), workspace=tmp_path)

    events = [event async for event in agent.run("fail once")]

    error_event = next(
        event
        for event in events
        if isinstance(event, ToolCallResultEvent) and event.is_error
    )
    assert error_event.output == expected_error
    assert isinstance(events[-1], TurnEndEvent)
    stored_result = next(
        message for message in agent._session.messages() if message.role == "tool"
    )
    result_block = next(
        block for block in stored_result.content if isinstance(block, ToolResultBlock)
    )
    assert result_block.call_id == "call_1"
    assert result_block.name == tool.name
    assert result_block.is_error is True
    assert result_block.content == expected_error


@pytest.mark.parametrize("finish_kind", ["error", "max_tokens", "aborted"])
@pytest.mark.asyncio
async def test_run_stops_on_terminal_finish_without_looping(
    finish_kind: str,
    tmp_path: Path,
) -> None:
    model = ScriptedModel(
        [
            [
                TextDelta(index=0, text="partial"),
                FinishChunk(
                    reason=FinishReason(
                        kind=finish_kind,
                        failure={"message": "failed"}
                        if finish_kind in {"error", "aborted"}
                        else None,
                    )
                ),
            ]
        ]
    )
    agent = BaseReactAgent(model=model, tools=ToolRegister(), workspace=tmp_path)

    events = [event async for event in agent.run("stop")]

    assert len(model.requests) == 1
    assert isinstance(events[-1], TurnEndEvent)
    assert agent._session.messages()[-1] == SessionMessage(
        role="assistant",
        content=(TextBlock(text="partial"),),
    )
    assert isinstance(agent._session.records[-1], TurnEndEvent)
    assert agent._session.records[-1].reason == {
        "error": "error",
        "max_tokens": "max_token",
        "aborted": "aborted",
    }[finish_kind]


@pytest.mark.asyncio
async def test_init_creates_local_jsonl_session(tmp_path: Path) -> None:
    agent = BaseReactAgent(
        model=ScriptedModel([]),
        tools=ToolRegister(),
        workspace=tmp_path,
    )

    assert isinstance(agent._session, Session)
    assert isinstance(agent._session.storage, LocalJSONLStorage)
    assert agent._session.header.cwd == str(tmp_path)
    assert agent._session.header.model == "unknown:scripted"
    assert (tmp_path / ".javis" / "sessions" / f"{agent._session.id}.jsonl").is_file()
