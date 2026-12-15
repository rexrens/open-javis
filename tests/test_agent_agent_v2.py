from __future__ import annotations

import asyncio
import importlib
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from javis.agent.agent.agent import (
    BaseReactAgent as BaseReactAgentV2,
)
from javis.agent.agent.agent import (
    _session_to_model_message,
)
from javis.agent.model.model import Model
from javis.agent.model.proto import (
    FinishChunk,
    FinishReason,
    LlmFailure,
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
from javis.agent.tools.base import (
    BaseTool,
    ToolCallResult,
    ToolExecutionContext,
    ToolRegister,
)
from javis.agent.type import (
    AssistantMessageEvent,
    ReasoningDeltaEvent,
    ReasoningEndEvent,
    ReasoningStartEvent,
    StepEndEvent,
    StepStartEvent,
    TextBlock as SessionTextBlock,
    TextDeltaEvent,
    ToolCallBlock as SessionToolCallBlock,
    ToolCallResultEvent,
    ToolCallStartEvent,
    TurnEndEvent,
    TurnStartEvent,
    UserMessageEvent,
)


def test_agent_v2_module_is_importable_by_name() -> None:
    module = importlib.import_module("javis.agent.agent.agent_v2")

    assert hasattr(module, "BaseReactAgent")


def test_agent_v2_exposes_cli_state(tmp_path: Path) -> None:
    model = ScriptedModel([])
    tools = ToolRegister()

    agent = BaseReactAgentV2(
        model=model,
        tools=tools,
        workspace=tmp_path,
        persona="coder",
    )

    assert agent.model is model
    assert agent.tools is tools
    assert agent.persona == "coder"
    assert agent.session.id
    assert agent.turn == 0
    assert agent.tokens == 0


@pytest.mark.asyncio
async def test_agent_v2_runs_tools_in_configured_workspace(tmp_path: Path) -> None:
    tool = WorkspaceRecordingTool()
    model = ScriptedModel(
        [
            [
                ToolCallDelta(
                    index=0,
                    id="call_1",
                    name="record_cwd",
                    arguments_delta="{}",
                ),
                FinishChunk(reason=FinishReason(kind="tool_calls")),
            ],
            [
                TextDelta(index=0, text="done"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ],
        ]
    )
    agent = BaseReactAgentV2(
        model=model,
        tools=ToolRegister(tool),
        workspace=tmp_path,
    )

    events = [event async for event in agent.run("check cwd")]

    result = next(event for event in events if isinstance(event, ToolCallResultEvent))
    assert tool.cwds == [tmp_path.resolve()]
    assert result.output == str(tmp_path.resolve())


@pytest.mark.asyncio
async def test_agent_v2_accumulates_usage_tokens() -> None:
    model = ScriptedModel(
        [
            [
                UsageChunk(
                    usage=TokenUsage(
                        input_tokens=3,
                        output_tokens=2,
                        cache_read_tokens=1,
                    )
                ),
                TextDelta(index=0, text="done"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ]
        ]
    )
    agent = BaseReactAgentV2(model=model, tools=ToolRegister())

    await _collect(agent.run("count tokens"))

    assert agent.tokens == 6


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


class FlakyModel(Model):
    def __init__(self) -> None:
        super().__init__(model="flaky")
        self.calls = 0

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        raise NotImplementedError

    async def ainvoke(self, request: ModelRequest) -> ModelResponse:
        raise NotImplementedError

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Iterator[StreamChunk]:
        raise NotImplementedError

    async def ainvoke_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("model exploded")
        yield TextDelta(index=0, text="recovered")
        yield FinishChunk(reason=FinishReason(kind="stop"))


class BlockingModel(Model):
    def __init__(self) -> None:
        super().__init__(model="blocking")
        self.requests: list[ModelRequest] = []
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()
        self.calls = 0

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        raise NotImplementedError

    async def ainvoke(self, request: ModelRequest) -> ModelResponse:
        raise NotImplementedError

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Iterator[StreamChunk]:
        raise NotImplementedError

    async def ainvoke_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        self.calls += 1
        if self.calls == 1:
            yield TextDelta(index=0, text="first")
            self.first_started.set()
            await self.release_first.wait()
        else:
            yield TextDelta(index=0, text="steered")
        yield FinishChunk(reason=FinishReason(kind="stop"))


class EchoArgs(BaseModel):
    text: str


class EchoTool(BaseTool):
    name = "echo"
    description = "Return the supplied text."
    args_schema = EchoArgs

    async def _run(
        self,
        context: ToolExecutionContext,
        args: BaseModel | None,
    ) -> ToolCallResult:
        assert isinstance(args, EchoArgs)
        return ToolCallResult(output=args.text)


class EmptyArgs(BaseModel):
    pass


class WorkspaceRecordingTool(BaseTool):
    name = "record_cwd"
    description = "Record the tool execution workspace."
    args_schema = EmptyArgs

    def __init__(self) -> None:
        self.cwds: list[Path] = []

    async def _run(
        self,
        context: ToolExecutionContext,
        args: BaseModel | None,
    ) -> ToolCallResult:
        self.cwds.append(context.cwd)
        return ToolCallResult(output=str(context.cwd))


class ExplodingTool(BaseTool):
    name = "explode"
    description = "Always fail."
    args_schema = EmptyArgs

    async def _run(
        self,
        context: ToolExecutionContext,
        args: BaseModel | None,
    ) -> ToolCallResult:
        raise RuntimeError("tool exploded")


async def _collect(events: AsyncIterator[Any]) -> list[Any]:
    return [event async for event in events]


def test_session_to_model_message_maps_history_in_order() -> None:
    history = [
        {
            "role": "system",
            "content": "Follow the instructions.",
            "timestamp": "2026-12-10T00:00:00+00:00",
        },
        {
            "role": "user",
            "content": "Hello",
            "timestamp": "2026-12-10T00:00:01+00:00",
        },
        {
            "role": "assistant",
            "content": "Hi",
            "timestamp": "2026-12-10T00:00:02+00:00",
        },
        {
            "role": "tool",
            "content": "tool output",
            "tool_call_id": "call_1",
            "name": "echo",
            "is_error": False,
            "timestamp": "2026-12-10T00:00:03+00:00",
        },
    ]

    request = _session_to_model_message(history, [])

    assert request.messages == [
        Message(role="system", content=[TextBlock(text="Follow the instructions.")]),
        Message(role="user", content=[TextBlock(text="Hello")]),
        Message(role="assistant", content=[TextBlock(text="Hi")]),
        Message(
            role="tool",
            content=[
                ToolResultBlock(
                    tool_call_id="call_1",
                    content="tool output",
                    is_error=False,
                )
            ],
        ),
    ]


@pytest.mark.asyncio
async def test_run_turn_persists_assistant_and_tool_messages() -> None:
    model = ScriptedModel(
        [
            [
                TextDelta(index=0, text="checking"),
                ToolCallDelta(
                    index=1,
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
    agent = BaseReactAgentV2(model=model, tools=ToolRegister(EchoTool()))

    await agent._run_turn("use echo")

    assert agent._session.get_history() == [
        {
            "role": "user",
            "content": "use echo",
            "timestamp": agent._session.get_history()[0]["timestamp"],
        },
        {
            "role": "assistant",
            "content": "checking",
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "echo",
                    "arguments": '{"text":"hi"}',
                }
            ],
            "timestamp": agent._session.get_history()[1]["timestamp"],
        },
        {
            "role": "tool",
            "content": "hi",
            "tool_call_id": "call_1",
            "name": "echo",
            "is_error": False,
            "timestamp": agent._session.get_history()[2]["timestamp"],
        },
        {
            "role": "assistant",
            "content": "done",
            "timestamp": agent._session.get_history()[3]["timestamp"],
        },
    ]
    assert model.requests[1].messages == [
        Message.user("use echo"),
        Message(
            role="assistant",
            content=[
                TextBlock(text="checking"),
                ToolCallBlock(
                    id="call_1",
                    name="echo",
                    arguments='{"text":"hi"}',
                ),
            ],
        ),
        Message(
            role="tool",
            content=[
                ToolResultBlock(
                    tool_call_id="call_1",
                    content="hi",
                    is_error=False,
                )
            ],
        ),
    ]


@pytest.mark.asyncio
async def test_assistant_message_event_uses_session_content_blocks() -> None:
    model = ScriptedModel(
        [
            [
                TextDelta(index=0, text="checking"),
                ToolCallDelta(
                    index=1,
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
    agent = BaseReactAgentV2(model=model, tools=ToolRegister(EchoTool()))

    events = await _collect(agent.run("use echo"))

    assistant_events = [
        event for event in events if isinstance(event, AssistantMessageEvent)
    ]
    assert len(assistant_events) == 2
    assert assistant_events[0].content == (
        SessionTextBlock(text="checking"),
        SessionToolCallBlock(
            call_id="call_1",
            name="echo",
            arguments={"text": "hi"},
        ),
    )
    assert assistant_events[1].content == (SessionTextBlock(text="done"),)


@pytest.mark.asyncio
async def test_run_streams_a_complete_turn_and_clears_driver_task() -> None:
    model = ScriptedModel(
        [
            [
                TextDelta(index=0, text="hello"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ]
        ]
    )
    agent = BaseReactAgentV2(model=model, tools=ToolRegister())

    events = [event async for event in agent.run("hi")]

    assert [type(event) for event in events] == [
        TurnStartEvent,
        UserMessageEvent,
        StepStartEvent,
        TextDeltaEvent,
        AssistantMessageEvent,
        StepEndEvent,
        TurnEndEvent,
    ]
    assert events[-1].reason == "complete"
    assert agent._task is None


@pytest.mark.asyncio
async def test_run_idle_uses_turn_queue() -> None:
    model = ScriptedModel(
        [
            [
                TextDelta(index=0, text="hello"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ]
        ]
    )
    agent = BaseReactAgentV2(model=model, tools=ToolRegister())

    events_iter = agent.run("hi")

    assert agent._inbox.inbound_turn.qsize() == 1
    assert agent._inbox.inbound_step.qsize() == 0
    events = await _collect(events_iter)
    assert isinstance(events[-1], TurnEndEvent)
    assert events[-1].reason == "complete"


@pytest.mark.asyncio
async def test_run_streams_reasoning_as_a_closed_block() -> None:
    model = ScriptedModel(
        [
            [
                ReasoningDelta(index=0, text="thinking"),
                TextDelta(index=1, text="answer"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ]
        ]
    )
    agent = BaseReactAgentV2(model=model, tools=ToolRegister())

    events = [event async for event in agent.run("hi")]

    assert [type(event) for event in events] == [
        TurnStartEvent,
        UserMessageEvent,
        StepStartEvent,
        ReasoningStartEvent,
        ReasoningDeltaEvent,
        ReasoningEndEvent,
        TextDeltaEvent,
        AssistantMessageEvent,
        StepEndEvent,
        TurnEndEvent,
    ]
    assert events[-1].reason == "complete"


@pytest.mark.asyncio
async def test_run_busy_prompt_is_inserted_into_next_step() -> None:
    model = BlockingModel()
    agent = BaseReactAgentV2(model=model, tools=ToolRegister())

    first_task = asyncio.create_task(_collect(agent.run("first")))
    await asyncio.wait_for(model.first_started.wait(), timeout=1)
    second_task = asyncio.create_task(_collect(agent.run("steered")))
    await asyncio.wait_for(_wait_until(lambda: agent._inbox.inbound_step.qsize() == 1), timeout=1)
    model.release_first.set()

    first_events, second_events = await asyncio.gather(first_task, second_task)

    assert len([event for event in first_events if isinstance(event, TurnStartEvent)]) == 1
    assert len([event for event in first_events if isinstance(event, StepStartEvent)]) == 2
    assert len([event for event in first_events if isinstance(event, TurnEndEvent)]) == 1
    assert second_events == []
    requests = model_requests_for_test(model)
    assert requests[1].messages[-1] == Message.user("steered")
    assert agent._turn_index == 1


@pytest.mark.asyncio
async def test_run_immediate_second_call_is_steered_before_driver_starts() -> None:
    model = ScriptedModel(
        [
            [
                TextDelta(index=0, text="first"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ],
            [
                TextDelta(index=0, text="second"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ],
        ]
    )
    agent = BaseReactAgentV2(model=model, tools=ToolRegister())

    first_events_iter = agent.run("first")
    second_events_iter = agent.run("second")
    first_events, second_events = await asyncio.gather(
        _collect(first_events_iter),
        _collect(second_events_iter),
    )

    assert [event.turn for event in first_events if isinstance(event, TurnStartEvent)] == [1]
    assert len([event for event in first_events if isinstance(event, StepStartEvent)]) == 2
    assert second_events == []
    assert agent._turn_index == 1


@pytest.mark.asyncio
async def test_run_recovers_after_model_exception() -> None:
    model = FlakyModel()
    agent = BaseReactAgentV2(model=model, tools=ToolRegister())

    failed_events = [event async for event in agent.run("fail once")]

    assert [type(event) for event in failed_events] == [
        TurnStartEvent,
        UserMessageEvent,
        StepStartEvent,
        StepEndEvent,
        TurnEndEvent,
    ]
    assert failed_events[-1].reason == "error"
    assert failed_events[-1].reason_detail["error_type"] == "RuntimeError"
    assert agent._task is None

    recovered_events = [event async for event in agent.run("retry")]

    assert isinstance(recovered_events[-1], TurnEndEvent)
    assert recovered_events[-1].reason == "complete"
    assert model.calls == 2


@pytest.mark.asyncio
async def test_run_preserves_terminal_finish_failure() -> None:
    model = ScriptedModel(
        [
            [
                FinishChunk(
                    reason=FinishReason(
                        kind="error",
                        failure=LlmFailure(message="provider exploded"),
                    )
                )
            ]
        ]
    )
    agent = BaseReactAgentV2(model=model, tools=ToolRegister())

    events = [event async for event in agent.run("hi")]

    assert [type(event) for event in events] == [
        TurnStartEvent,
        UserMessageEvent,
        StepStartEvent,
        StepEndEvent,
        TurnEndEvent,
    ]
    assert events[-1].reason == "error"
    assert events[-1].reason_detail["finish_kind"] == "error"
    assert events[-1].reason_detail["failure"]["message"] == "provider exploded"


@pytest.mark.asyncio
async def test_run_cancellation_ends_turn_and_clears_driver_task() -> None:
    model = BlockingModel()
    agent = BaseReactAgentV2(model=model, tools=ToolRegister())

    events_task = asyncio.create_task(_collect(agent.run("cancel me")))
    await asyncio.wait_for(model.first_started.wait(), timeout=1)
    driver = agent._task
    assert driver is not None
    driver.cancel()
    with pytest.raises(asyncio.CancelledError):
        await driver

    events = await asyncio.wait_for(events_task, timeout=1)

    assert [type(event) for event in events] == [
        TurnStartEvent,
        UserMessageEvent,
        StepStartEvent,
        TextDeltaEvent,
        StepEndEvent,
        TurnEndEvent,
    ]
    assert events[-1].reason == "aborted"
    assert agent._task is None


@pytest.mark.asyncio
async def test_run_sequential_consumers_receive_only_their_own_turn() -> None:
    model = ScriptedModel(
        [
            [
                TextDelta(index=0, text="one"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ],
            [
                TextDelta(index=0, text="two"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ],
        ]
    )
    agent = BaseReactAgentV2(model=model, tools=ToolRegister())

    first_events = await _collect(agent.run("one"))
    second_events = await _collect(agent.run("two"))

    first_starts = [event for event in first_events if isinstance(event, TurnStartEvent)]
    second_starts = [event for event in second_events if isinstance(event, TurnStartEvent)]
    assert [event.turn for event in first_starts] == [1]
    assert [event.turn for event in second_starts] == [2]


@pytest.mark.asyncio
async def test_run_stops_at_max_steps_with_blocked_turn_end() -> None:
    model = ScriptedModel(
        [
            [
                ToolCallDelta(index=0, id="call_1", name="echo", arguments_delta='{"text":"hi"}'),
                FinishChunk(reason=FinishReason(kind="tool_calls")),
            ]
        ]
    )
    agent = BaseReactAgentV2(
        model=model,
        tools=ToolRegister(EchoTool()),
        max_steps=1,
    )

    events = [event async for event in agent.run("loop")]

    assert isinstance(events[-1], TurnEndEvent)
    assert events[-1].reason == "blocked"
    assert events[-1].reason_detail["reason"] == "max_steps"


@pytest.mark.parametrize(
    ("tool_name", "arguments", "tools", "expected_error"),
    [
        ("echo", "{not-json", ToolRegister(EchoTool()), "Expecting property name"),
        ("missing", "{}", ToolRegister(), "unknown tool: missing"),
        ("explode", "{}", ToolRegister(ExplodingTool()), "RuntimeError: tool exploded"),
    ],
)
@pytest.mark.asyncio
async def test_tool_errors_are_reported_and_do_not_kill_driver(
    tool_name: str,
    arguments: str,
    tools: ToolRegister,
    expected_error: str,
) -> None:
    model = ScriptedModel(
        [
            [
                ToolCallDelta(
                    index=0,
                    id="call_1",
                    name=tool_name,
                    arguments_delta=arguments,
                ),
                FinishChunk(reason=FinishReason(kind="tool_calls")),
            ],
            [
                TextDelta(index=0, text="recovered"),
                FinishChunk(reason=FinishReason(kind="stop")),
            ],
        ]
    )
    agent = BaseReactAgentV2(model=model, tools=tools)

    events = [event async for event in agent.run("use tool")]

    start = next(event for event in events if isinstance(event, ToolCallStartEvent))
    assert start.call_id == "call_1"
    assert start.name == tool_name
    result = next(event for event in events if isinstance(event, ToolCallResultEvent))
    assert result.is_error is True
    assert expected_error in result.output
    assert isinstance(events[-1], TurnEndEvent)
    assert events[-1].reason == "complete"


async def _wait_until(predicate: Any) -> None:
    while not predicate():
        await asyncio.sleep(0)


def model_requests_for_test(model: Model) -> list[ModelRequest]:
    requests = getattr(model, "requests", None)
    assert isinstance(requests, list)
    return requests
