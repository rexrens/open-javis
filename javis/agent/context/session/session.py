from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Self, TypeVar, cast

from pydantic import BaseModel

from ...type import (
    AgentEvent,
    AssistantMessageEvent,
    ContentBlock,
    Message,
    ReasoningBlock,
    ReasoningDeltaEvent,
    SessionHeader,
    StepEndEvent,
    StepStartEvent,
    SystemMessageEvent,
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
from .storage import LocalJSONLStorage

_EventT = TypeVar("_EventT", bound=BaseModel)


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _new_session_id() -> str:
    return uuid.uuid4().hex


class Session:
    """In-memory session view backed by an append-only AgentEvent log."""

    def __init__(self, header: SessionHeader, storage: LocalJSONLStorage):
        self.header = header
        self.storage = storage
        self._records: list[AgentEvent] = []
        self._seq = 0
        self._turn = 0
        self._step = 0
        self._closed = False

    @classmethod
    def create(
        cls,
        storage: LocalJSONLStorage,
        *,
        cwd: str,
        model: str,
        source: str = "cli",
        title: str | None = None,
        extra: dict[str, Any] | None = None,
        session_id: str | None = None,
        version: str = "1",
    ) -> tuple[bool, Session|None]:
        header = SessionHeader(
            id=session_id or _new_session_id(),
            version=version,
            created_at=_utcnow_iso(),
            cwd=cwd,
            model=model,
            source=source,  # type: ignore[arg-type]
            title=title,
            extra=extra or {},
        )

        if storage.create(header):
            return (True, cls(header, storage))
        else:
            return (False, None)

    @classmethod
    def open(cls, storage: LocalJSONLStorage, session_id: str) -> Session:
        session = cls(storage.read_header(session_id), storage)
        session._load()
        return session

    @property
    def id(self) -> str:
        return self.header.id

    @property
    def records(self) -> tuple[AgentEvent, ...]:
        return tuple(self._records)

    @property
    def turn(self) -> int:
        return self._turn

    @property
    def step(self) -> int:
        return self._step

    @property
    def closed(self) -> bool:
        return self._closed

    def _load(self) -> None:
        self._records.clear()
        self._seq = 0
        self._turn = 0
        self._step = 0
        for event in self.storage.iter_records(self.id):
            self._records.append(event)
            self._seq = max(self._seq, event.seq + 1)
            if isinstance(event, TurnStartEvent):
                self._turn = max(self._turn, event.turn)
                self._step = 0
            elif isinstance(event, StepStartEvent):
                self._turn = max(self._turn, event.turn)
                self._step = max(self._step, event.step)

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError(f"session {self.id} is closed")

    def _persist(self, event: AgentEvent) -> None:
        self.storage.append(self.id, event)
        self._records.append(event)

    def emit(self, event_type: type[_EventT], **payload: Any) -> _EventT:
        """Create, persist, and return one event with the next sequence number."""
        self._require_open()
        seq = self._seq
        event = event_type(seq=seq, timestamp=datetime.now(UTC), **payload)
        self._seq += 1
        self._persist(cast(AgentEvent, event))
        return event

    def start_turn(self) -> TurnStartEvent:
        self._turn += 1
        self._step = 0
        return self.emit(TurnStartEvent, turn=self._turn)

    def end_turn(self, reason: str = "complete", **detail: Any) -> TurnEndEvent:
        return self.emit(
            TurnEndEvent,
            turn=self._turn,
            reason=reason,
            reason_detail=detail,
        )

    def start_step(self) -> StepStartEvent:
        if self._turn < 1:
            raise RuntimeError("cannot start a step outside a turn")
        self._step += 1
        return self.emit(StepStartEvent, turn=self._turn, step=self._step)

    def end_step(self) -> StepEndEvent:
        if self._step < 1:
            raise RuntimeError("cannot end a step before it starts")
        return self.emit(StepEndEvent, turn=self._turn, step=self._step)

    def add_user_message(
        self, content: tuple[ContentBlock, ...]
    ) -> UserMessageEvent:
        return self.emit(UserMessageEvent, content=content)

    def add_system_message(
        self, content: tuple[ContentBlock, ...]
    ) -> SystemMessageEvent:
        return self.emit(SystemMessageEvent, content=content)

    def add_assistant_message(
        self, content: tuple[ContentBlock, ...]
    ) -> AssistantMessageEvent:
        return self.emit(AssistantMessageEvent, content=content)

    def add_message(self, message: Message) -> AgentEvent | tuple[AgentEvent, ...]:
        """Compatibility helper for callers that already hold a Message."""
        if message.role == "user":
            return self.add_user_message(message.content)
        if message.role == "system":
            return self.add_system_message(message.content)
        if message.role == "assistant":
            return self.add_assistant_message(message.content)
        results: list[AgentEvent] = []
        for block in message.content:
            if not isinstance(block, ToolResultBlock):
                raise ValueError("tool messages may only contain ToolResultBlock")
            results.append(
                self.emit(
                    ToolCallResultEvent,
                    call_id=block.call_id,
                    name=block.name or "",
                    output=block.content,
                    is_error=block.is_error,
                )
            )
        return tuple(results)

    #todo: 这里太慢，需要重构
    def messages(self) -> list[Message]:
        """Derive model-ready messages solely from the persisted event stream."""
        messages: list[Message] = []
        reasoning_parts: list[str] = []
        text_parts: list[str] = []
        tool_calls: list[ToolCallBlock] = []
        tool_messages: list[Message] = []
        in_step = False

        def finish_step() -> None:
            nonlocal reasoning_parts, text_parts, tool_calls, tool_messages
            content: list[ContentBlock] = []
            reasoning = "".join(reasoning_parts)
            if reasoning:
                content.append(ReasoningBlock(text=reasoning))
            text = "".join(text_parts)
            if text:
                content.append(TextBlock(text=text))
            content.extend(tool_calls)
            if content:
                messages.append(Message(role="assistant", content=tuple(content)))
            messages.extend(tool_messages)
            reasoning_parts = []
            text_parts = []
            tool_calls = []
            tool_messages = []

        for event in self._records:
            if isinstance(event, StepStartEvent):
                finish_step()
                in_step = True
            elif isinstance(event, StepEndEvent):
                finish_step()
                in_step = False
            elif isinstance(event, UserMessageEvent):
                messages.append(Message(role="user", content=event.content))
            elif isinstance(event, SystemMessageEvent):
                messages.append(Message(role="system", content=event.content))
            elif isinstance(event, AssistantMessageEvent):
                messages.append(Message(role="assistant", content=event.content))
            elif isinstance(event, ReasoningDeltaEvent) and in_step:
                reasoning_parts.append(event.text)
            elif isinstance(event, TextDeltaEvent) and in_step:
                text_parts.append(event.text)
            elif isinstance(event, ToolCallStartEvent) and in_step:
                tool_calls.append(
                    ToolCallBlock(
                        call_id=event.call_id,
                        name=event.name,
                        arguments=event.arguments,
                    )
                )
            elif isinstance(event, ToolCallResultEvent):
                message = Message(
                    role="tool",
                    content=(
                        ToolResultBlock(
                            call_id=event.call_id,
                            name=event.name,
                            content=event.output,
                            is_error=event.is_error,
                        ),
                    ),
                )
                if in_step:
                    tool_messages.append(message)
                else:
                    messages.append(message)

        if in_step:
            finish_step()
        return messages

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return (
            f"<Session id={self.id!r} turn={self._turn} step={self._step} "
            f"records={len(self._records)} closed={self._closed}>"
        )


__all__ = ["LocalJSONLStorage", "Session"]
