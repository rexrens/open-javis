from __future__ import annotations

import pytest
from pydantic import TypeAdapter

from javis.agent.type import (
    AgentEvent,
    ReasoningDeltaEvent,
    ReasoningEndEvent,
    ReasoningStartEvent,
    SessionType,
    StepEndEvent,
    StepStartEvent,
    TextBlock,
    TextDeltaEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
    TurnEndEvent,
    TurnStartEvent,
    UserMessageEvent,
)


def test_agent_event_union_round_trips_every_agent_event_type() -> None:
    events = [
        TurnStartEvent(seq=0, turn=1),
        UserMessageEvent(
            seq=1,
            content=(TextBlock(text="hello"),),
        ),
        StepStartEvent(seq=2, turn=1, step=1),
        ReasoningStartEvent(seq=3),
        ReasoningDeltaEvent(seq=4, index=0, text="thinking"),
        ReasoningEndEvent(seq=5),
        TextDeltaEvent(seq=6, index=1, text="answer"),
        ToolCallStartEvent(
            seq=7,
            call_id="call_1",
            name="echo",
            arguments={"text": "hi"},
        ),
        ToolCallResultEvent(
            seq=8,
            call_id="call_1",
            name="echo",
            output="hi",
            is_error=False,
        ),
        StepEndEvent(seq=9, turn=1, step=1),
        TurnEndEvent(seq=10, turn=1),
    ]
    adapter = TypeAdapter(AgentEvent)

    for event in events:
        payload = event.model_dump(mode="json")
        restored = adapter.validate_python(payload)

        assert type(restored) is type(event)
        assert restored.model_dump(mode="json") == payload


@pytest.mark.parametrize(
    ("event_type", "wire_type"),
    [
        (TurnStartEvent, SessionType.turn_start),
        (UserMessageEvent, SessionType.user),
        (StepStartEvent, SessionType.step_start),
        (ReasoningStartEvent, SessionType.reasoning_start),
        (ReasoningDeltaEvent, SessionType.reasoning_delta),
        (ReasoningEndEvent, SessionType.reasoning_end),
        (TextDeltaEvent, SessionType.text_delta),
        (ToolCallStartEvent, SessionType.tool_call_start),
        (ToolCallResultEvent, SessionType.tool_call_result),
        (StepEndEvent, SessionType.step_end),
        (TurnEndEvent, SessionType.turn_end),
    ],
)
def test_agent_events_use_session_type_discriminator(
    event_type: type[AgentEvent],
    wire_type: SessionType,
) -> None:
    assert event_type.model_fields["type"].default is wire_type
