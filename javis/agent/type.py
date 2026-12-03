from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class SessionType(StrEnum):
    header = "session/header"

    turn_start = "turn_start"
    turn_end = "turn_end"
    step_start = "step_start"
    step_end = "step_end"

    user = "user"
    system = "system"
    assistant = "assistant"

    reasoning_start = "reasoning_start"
    reasoning_delta = "reasoning_delta"
    reasoning_end = "reasoning_end"
    text_delta = "text_delta"

    tool_call_start = "tool_call_start"
    tool_call_result = "tool_call_result"


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: SessionType
    seq: int = Field(ge=0)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    ignore: bool = False


class SessionHeader(_Record):
    type: Literal[SessionType.header] = SessionType.header
    seq: int = 0
    version: str
    id: str
    created_at: str
    cwd: str
    model: str
    source: Literal["cli", "tui", "web", "backend", "im", "subagent"]
    fork_seq: int | None = None
    title: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class TurnStartEvent(_Record):
    type: Literal[SessionType.turn_start] = SessionType.turn_start
    turn: int = Field(ge=1)


class TurnEndEvent(_Record):
    type: Literal[SessionType.turn_end] = SessionType.turn_end
    turn: int = Field(ge=1)
    reason: str = "complete"
    reason_detail: dict[str, Any] = Field(default_factory=dict)


class StepStartEvent(_Record):
    type: Literal[SessionType.step_start] = SessionType.step_start
    turn: int = Field(ge=1)
    step: int = Field(ge=1)


class StepEndEvent(_Record):
    type: Literal[SessionType.step_end] = SessionType.step_end
    turn: int = Field(ge=1)
    step: int = Field(ge=1)


class _ContentBlock(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class TextBlock(_ContentBlock):
    type: Literal["text"] = "text"
    text: str = ""


class ReasoningBlock(_ContentBlock):
    type: Literal["reasoning"] = "reasoning"
    text: str = ""


class ToolCallBlock(_ContentBlock):
    type: Literal["tool_call"] = "tool_call"
    call_id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolResultBlock(_ContentBlock):
    type: Literal["tool_result"] = "tool_result"
    call_id: str
    name: str | None = None
    content: str = ""
    is_error: bool = False


ContentBlock = Annotated[
    TextBlock | ReasoningBlock | ToolCallBlock | ToolResultBlock,
    Field(discriminator="type"),
]


class Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["system", "user", "assistant", "tool"]
    content: tuple[ContentBlock, ...] = ()


class UserMessageEvent(_Record):
    type: Literal[SessionType.user] = SessionType.user
    role: Literal["user"] = "user"
    content: tuple[ContentBlock, ...] = ()


class SystemMessageEvent(_Record):
    type: Literal[SessionType.system] = SessionType.system
    role: Literal["system"] = "system"
    content: tuple[ContentBlock, ...] = ()


class AssistantMessageEvent(_Record):
    type: Literal[SessionType.assistant] = SessionType.assistant
    role: Literal["assistant"] = "assistant"
    content: tuple[ContentBlock, ...] = ()


class ReasoningStartEvent(_Record):
    type: Literal[SessionType.reasoning_start] = SessionType.reasoning_start


class ReasoningDeltaEvent(_Record):
    type: Literal[SessionType.reasoning_delta] = SessionType.reasoning_delta
    index: int = Field(ge=0)
    text: str


class ReasoningEndEvent(_Record):
    type: Literal[SessionType.reasoning_end] = SessionType.reasoning_end


class TextDeltaEvent(_Record):
    type: Literal[SessionType.text_delta] = SessionType.text_delta
    index: int = Field(ge=0)
    text: str


class ToolCallStartEvent(_Record):
    type: Literal[SessionType.tool_call_start] = SessionType.tool_call_start
    call_id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolCallResultEvent(_Record):
    type: Literal[SessionType.tool_call_result] = SessionType.tool_call_result
    call_id: str
    name: str
    output: str = ""
    is_error: bool = False


AgentEvent = Annotated[
    TurnStartEvent
    | TurnEndEvent
    | StepStartEvent
    | StepEndEvent
    | UserMessageEvent
    | SystemMessageEvent
    | AssistantMessageEvent
    | ReasoningStartEvent
    | ReasoningDeltaEvent
    | ReasoningEndEvent
    | TextDeltaEvent
    | ToolCallStartEvent
    | ToolCallResultEvent,
    Field(discriminator="type"),
]


