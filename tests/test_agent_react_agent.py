from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from javis.agent.agent.agent import BaseReactAgent
from javis.agent.agent.protocol import (
    ReasoningDeltaEvent,
    ReasoningEndEvent,
    ReasoningStartEvent,
    StepEndEvent,
    StepStartEvent,
    TextDeltaEvent,
    ToolCallEndEvent,
    ToolCallErrorEvent,
    ToolCallStartEvent,
    TurnEndEvent,
    TurnStartEvent,
)
from javis.agent.context.session.session import (
    LocalJSONLStorage,
    MessageRecord,
    Session,
    StepEnd,
    StepStart,
    TurnEnd,
    TurnStart,
)
from javis.agent.context.session.session import (
    Message as StoredMessage,
)
from javis.agent.context.session.session import (
    TextBlock as StoredTextBlock,
)
from javis.agent.context.session.session import (
    ToolCallBlock as StoredToolCallBlock,
)
from javis.agent.model.model import Model
from javis.agent.model.proto import (
    BlockEnd,
    BlockStart,
    FinishChunk,
    FinishReason,
    ReasoningDelta,
    StreamChunk,
    TextBlock,
    TextDelta,
    TokenUsage,
    ToolCallBlock,
    ToolCallDelta,
    ToolResultBlock,
    UsageChunk,
)
from javis.agent.model.request import Message, ModelRequest
from javis.agent.model.response import ModelResponse
from javis.agent.tools.base import BaseTool, ToolCallResult, ToolExecutionContext, ToolRegister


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
        [
            [
                BlockStart(index=0, block_type="text"),
                TextDelta(index=0, text="hello"),
                BlockEnd(index=0, block=TextBlock(text="hello")),
                FinishChunk(reason=FinishReason(kind="stop")),
            ]
        ]
    )
    agent = BaseReactAgent(model=model, tools=ToolRegister(), workspace=tmp_path)

    events = [event async for event in agent.run("hi")]

    assert [type(event) for event in events] == [
        TurnStartEvent,
        StepStartEvent,
        TextDeltaEvent,
        StepEndEvent,
        TurnEndEvent,
    ]
    assert events[0].data == {"turn": 1, "prompt": "hi"}
    assert events[2].data == {"text": "hello"}
    assert model.requests[0].messages == [Message.user("hi")]
    stored = Session.open(agent._session.storage, agent._session.id)
    assert stored.messages() == [
        StoredMessage(role="user", content=(StoredTextBlock(text="hi"),)),
        StoredMessage(role="assistant", content=(StoredTextBlock(text="hello"),)),
    ]


@pytest.mark.asyncio
async def test_model_requests_use_session_messages_as_context(
    tmp_path: Path,
) -> None:
    model = ScriptedModel(
        [
            [
                TextDelta(index=0, text="continued"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ]
        ]
    )
    agent = BaseReactAgent(model=model, tools=ToolRegister(), workspace=tmp_path)
    agent._session.add_message(
        StoredMessage(
            role="user",
            content=(StoredTextBlock(text="earlier context"),),
        )
    )

    _ = [event async for event in agent.run("next prompt")]

    assert model.requests[0].messages == [
        Message.user("earlier context"),
        Message.user("next prompt"),
    ]


@pytest.mark.asyncio
async def test_run_executes_multiple_tools_and_uses_another_step(
    tmp_path: Path,
) -> None:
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
            [
                TextDelta(index=0, text="done"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ],
        ]
    )
    tool = EchoTool()
    tools = ToolRegister()
    tools.register(tool)
    agent = BaseReactAgent(model=model, tools=tools, workspace=tmp_path)

    events = [event async for event in agent.run("use echo")]

    assert [type(event) for event in events] == [
        TurnStartEvent,
        StepStartEvent,
        TextDeltaEvent,
        ToolCallStartEvent,
        ToolCallEndEvent,
        ToolCallStartEvent,
        ToolCallEndEvent,
        StepEndEvent,
        StepStartEvent,
        TextDeltaEvent,
        StepEndEvent,
        TurnEndEvent,
    ]
    assert [event.data for event in events if isinstance(event, ToolCallStartEvent)] == [
        {"id": "call_1", "name": "echo", "arguments": {"text": "hi"}},
        {"id": "call_2", "name": "echo", "arguments": {"text": "bye"}},
    ]
    assert model.requests[1].messages == [
        Message.user("use echo"),
        Message(
            role="assistant",
            content=[
                TextBlock(text="checking"),
                ToolCallBlock(id="call_1", name="echo", arguments='{"text":"hi"}'),
                ToolCallBlock(id="call_2", name="echo", arguments='{"text":"bye"}'),
            ],
        ),
        Message(
            role="tool",
            content=[
                ToolResultBlock(tool_call_id="call_1", content="hi", is_error=False)
            ],
        ),
        Message(
            role="tool",
            content=[
                ToolResultBlock(tool_call_id="call_2", content="bye", is_error=False)
            ],
        ),
    ]
    stored = Session.open(agent._session.storage, agent._session.id)
    stored_assistant = stored.messages()[1]
    assert len(
        [
            block
            for block in stored_assistant.content
            if isinstance(block, StoredToolCallBlock)
        ]
    ) == 2
    assert len(
        [message for message in stored.messages() if message.role == "tool_result"]
    ) == 2


@pytest.mark.asyncio
async def test_run_maps_workspace_reasoning_and_token_usage(tmp_path: Path) -> None:
    model = ScriptedModel(
        [
            [
                ReasoningDelta(index=0, text="think"),
                TextDelta(index=1, text="answer"),
                UsageChunk(
                    usage=TokenUsage(
                        input_tokens=3,
                        output_tokens=2,
                        cache_read_tokens=4,
                    )
                ),
                FinishChunk(reason=FinishReason(kind="stop")),
            ]
        ]
    )
    tool = EchoTool()
    tools = ToolRegister()
    tools.register(tool)
    agent = BaseReactAgent(model=model, tools=tools, workspace=tmp_path)

    events = [event async for event in agent.run("hi")]

    assert [type(event) for event in events] == [
        TurnStartEvent,
        StepStartEvent,
        ReasoningStartEvent,
        ReasoningDeltaEvent,
        ReasoningEndEvent,
        TextDeltaEvent,
        StepEndEvent,
        TurnEndEvent,
    ]
    assert events[3].data == {"text": "think"}
    assert agent.tokens == 9
    assert agent._cwd == tmp_path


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
                ToolCallDelta(
                    index=0,
                    id="call_1",
                    name=tool.name,
                    arguments_delta="{}",
                ),
                FinishChunk(reason=FinishReason(kind="tool_calls")),
            ],
            [
                TextDelta(index=0, text="recovered"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ],
        ]
    )
    tools = ToolRegister()
    tools.register(tool)
    agent = BaseReactAgent(model=model, tools=tools, workspace=tmp_path)

    events = [event async for event in agent.run("fail once")]

    error_event = next(event for event in events if isinstance(event, ToolCallErrorEvent))
    assert error_event.data["error"] == expected_error
    assert isinstance(events[-1], TurnEndEvent)
    stored = Session.open(agent._session.storage, agent._session.id)
    stored_result = next(
        message for message in stored.messages() if message.role == "tool_result"
    )
    assert stored_result.role == "tool_result"
    assert stored_result.call_id == "call_1"
    assert stored_result.name == tool.name
    assert stored_result.is_error is True
    assert stored_result.content == (StoredTextBlock(text=expected_error),)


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
                        failure=(
                            {"message": "failed"}
                            if finish_kind in {"error", "aborted"}
                            else None
                        ),
                    )
                ),
            ]
        ]
    )
    agent = BaseReactAgent(model=model, tools=ToolRegister(), workspace=tmp_path)

    events = [event async for event in agent.run("stop")]

    assert len(model.requests) == 1
    assert isinstance(events[-1], TurnEndEvent)
    stored = Session.open(agent._session.storage, agent._session.id)
    assert stored.messages()[-1] == StoredMessage(
        role="assistant",
        content=(StoredTextBlock(text="partial"),),
    )
    assert isinstance(stored.records[-1], TurnEnd)
    assert stored.records[-1].reason == {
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
    assert (
        tmp_path / ".javis" / "sessions" / f"{agent._session.id}.jsonl"
    ).is_file()


@pytest.mark.asyncio
async def test_run_persists_turn_steps_messages_and_tool_results(
    tmp_path: Path,
) -> None:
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
                ToolCallDelta(
                    index=1,
                    id="call_2",
                    name="echo",
                    arguments_delta='{"text":"bye"}',
                ),
                FinishChunk(reason=FinishReason(kind="tool_calls")),
            ],
            [
                TextDelta(index=0, text="done"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ],
        ]
    )
    tools = ToolRegister()
    tools.register(EchoTool())
    agent = BaseReactAgent(model=model, tools=tools, workspace=tmp_path)

    _ = [event async for event in agent.run("use echo")]

    stored = Session.open(agent._session.storage, agent._session.id)
    assert [type(record) for record in stored.records] == [
        TurnStart,
        MessageRecord,
        StepStart,
        MessageRecord,
        MessageRecord,
        MessageRecord,
        StepEnd,
        StepStart,
        MessageRecord,
        StepEnd,
        TurnEnd,
    ]
    assert stored.messages() == [
        StoredMessage(role="user", content=(StoredTextBlock(text="use echo"),)),
        StoredMessage(
            role="assistant",
            content=(
                StoredTextBlock(text="checking"),
                StoredToolCallBlock(
                    call_id="call_1",
                    name="echo",
                    arguments={"text": "hi"},
                ),
                StoredToolCallBlock(
                    call_id="call_2",
                    name="echo",
                    arguments={"text": "bye"},
                ),
            ),
        ),
        StoredMessage(
            role="tool_result",
            content=(StoredTextBlock(text="hi"),),
            call_id="call_1",
            name="echo",
        ),
        StoredMessage(
            role="tool_result",
            content=(StoredTextBlock(text="bye"),),
            call_id="call_2",
            name="echo",
        ),
        StoredMessage(
            role="assistant",
            content=(StoredTextBlock(text="done"),),
        ),
    ]
    assert isinstance(stored.records[-1], TurnEnd)
    assert stored.records[-1].reason == "complete"
