from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from javis.agent.context.session.session import LocalJSONLStorage, Session
from javis.agent.model.model import Model
from javis.agent.model.proto import (
    ContentBlock as ModelContentBlock,
    FinishChunk,
    FinishKind,
    ReasoningBlock as ModelReasoningBlock,
    ReasoningDelta,
    TextBlock as ModelTextBlock,
    TextDelta,
    ToolCallBlock as ModelToolCallBlock,
    ToolCallDelta,
    ToolResultBlock as ModelToolResultBlock,
    UsageChunk,
)
from javis.agent.model.request import Message, ModelRequest
from javis.agent.tools.base import ToolExecutionContext, ToolRegister
from javis.agent.type import (
    AgentEvent,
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
    ToolResultBlock,
    ToolCallStartEvent,
    TurnEndEvent,
    TurnStartEvent,
)


class BaseReactAgent:
    """A ReAct agent whose event stream is also its persisted session log."""

    def __init__(
        self,
        model: Model,
        tools: ToolRegister,
        workspace: Path | str | None = None,
        persona: str = "default",
        max_steps: int = 50,
    ) -> None:
        self.tokens = 0
        self.model = model
        self.persona = persona
        self.tools = tools
        self.max_steps = max_steps
        self._cwd = Path(workspace) if workspace is not None else Path.cwd()
    
        _, _session = Session.create(
            LocalJSONLStorage(self._cwd / ".javis" / "sessions"),
            cwd=str(self._cwd),
            model=f"{getattr(model, 'provider', 'unknown')}:{model.model}",
            source="cli",
        )
        if _ and _session:
            self._session = _session
        else:
            raise RuntimeError("Failed to create a new session.")

    @property
    def turn(self) -> int:
        return self._session.turn

    @property
    def session(self) -> Session:
        return self._session

    async def run(self, prompt: str) -> AsyncIterator[AgentEvent]:
        yield self._session.start_turn()
        yield self._session.add_user_message((TextBlock(text=prompt),))

        for step_index in range(self.max_steps):
            yield self._session.start_step()

            tool_calls: dict[int, dict[str, str]] = {}
            reasoning_open = False
            finish_kind: FinishKind = "stop"
            finish_failure: dict[str, Any] | None = None

            request = ModelRequest(
                messages=self._model_messages(),
                tools=self.tools.schemas(),
            )

            try:
                async for chunk in self.model.ainvoke_stream(request):
                    if isinstance(chunk, ReasoningDelta):
                        if not reasoning_open:
                            yield self._session.emit(ReasoningStartEvent)
                            reasoning_open = True
                        yield self._session.emit(
                            ReasoningDeltaEvent,
                            index=chunk.index,
                            text=chunk.text,
                        )
                    elif isinstance(chunk, TextDelta):
                        if reasoning_open:
                            yield self._session.emit(ReasoningEndEvent)
                            reasoning_open = False
                        yield self._session.emit(
                            TextDeltaEvent,
                            index=chunk.index,
                            text=chunk.text,
                        )
                    elif isinstance(chunk, ToolCallDelta):
                        if reasoning_open:
                            yield self._session.emit(ReasoningEndEvent)
                            reasoning_open = False
                        call = tool_calls.setdefault(
                            chunk.index,
                            {"id": "", "name": "", "arguments": ""},
                        )
                        if chunk.id:
                            call["id"] = chunk.id
                        if chunk.name:
                            call["name"] += chunk.name
                        call["arguments"] += chunk.arguments_delta
                    elif isinstance(chunk, UsageChunk):
                        self.tokens += (
                            chunk.usage.billed_input_tokens
                            + chunk.usage.output_tokens
                        )
                    elif isinstance(chunk, FinishChunk):
                        finish_kind = chunk.reason.kind
                        if chunk.reason.failure is not None:
                            finish_failure = chunk.reason.failure.model_dump(
                                mode="json"
                            )
            except Exception as error:
                if reasoning_open:
                    yield self._session.emit(ReasoningEndEvent)
                yield self._session.end_step()
                yield self._session.end_turn(
                    "error",
                    error_type=type(error).__name__,
                    error=str(error),
                )
                raise

            if reasoning_open:
                yield self._session.emit(ReasoningEndEvent)

            if finish_kind in {"error", "max_tokens", "aborted"}:
                yield self._session.end_step()
                detail: dict[str, Any] = {"finish_kind": finish_kind}
                if finish_failure is not None:
                    detail["failure"] = finish_failure
                yield self._session.end_turn(
                    self._turn_end_reason(finish_kind),
                    **detail,
                )
                return

            if tool_calls:
                for index in sorted(tool_calls):
                    call = tool_calls[index]
                    call.setdefault(
                        "fallback_id",
                        f"call_{self.turn}_{step_index + 1}_{index}",
                    )
                    async for event in self._run_tool(call):
                        yield event
                yield self._session.end_step()
                continue

            yield self._session.end_step()
            yield self._session.end_turn()
            return

        yield self._session.end_turn("blocked", reason="max_steps")

    async def _run_tool(self, call: dict[str, str]) -> AsyncIterator[AgentEvent]:
        call_id = call["id"] or call["fallback_id"]
        name = call["name"]
        raw_arguments = call["arguments"] or "{}"

        try:
            parsed = json.loads(raw_arguments)
            if not isinstance(parsed, dict):
                raise TypeError("tool arguments must be a JSON object")
        except (json.JSONDecodeError, TypeError) as parse_error:
            yield self._session.emit(
                ToolCallStartEvent,
                call_id=call_id,
                name=name,
                arguments={"_raw": raw_arguments},
            )
            yield self._session.emit(
                ToolCallResultEvent,
                call_id=call_id,
                name=name,
                output=str(parse_error),
                is_error=True,
            )
            return

        yield self._session.emit(
            ToolCallStartEvent,
            call_id=call_id,
            name=name,
            arguments=parsed,
        )

        tool = self.tools.get(name)
        if tool is None:
            yield self._session.emit(
                ToolCallResultEvent,
                call_id=call_id,
                name=name,
                output=f"unknown tool: {name}",
                is_error=True,
            )
            return

        try:
            result = await tool(ToolExecutionContext(cwd=self._cwd), parsed)
        except Exception as error:  # noqa: BLE001 - normalize the tool boundary
            yield self._session.emit(
                ToolCallResultEvent,
                call_id=call_id,
                name=name,
                output=f"{type(error).__name__}: {error}",
                is_error=True,
            )
            return

        yield self._session.emit(
            ToolCallResultEvent,
            call_id=call_id,
            name=name,
            output=result.output,
            is_error=result.is_error,
        )

    def _model_messages(self) -> list[Message]:
        return [self._to_model_message(message) for message in self._session.messages()]

    @staticmethod
    def _to_model_message(message: SessionMessage) -> Message:
        content: list[ModelContentBlock] = []
        for block in message.content:
            if isinstance(block, TextBlock):
                content.append(ModelTextBlock(text=block.text))
            elif isinstance(block, ReasoningBlock):
                content.append(ModelReasoningBlock(text=block.text))
            elif isinstance(block, ToolCallBlock):
                content.append(
                    ModelToolCallBlock(
                        id=block.call_id,
                        name=block.name,
                        arguments=json.dumps(
                            block.arguments,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    )
                )
            elif isinstance(block, ToolResultBlock):
                content.append(
                    ModelToolResultBlock(
                        tool_call_id=block.call_id,
                        content=block.content,
                        is_error=block.is_error,
                    )
                )
        return Message(role=message.role, content=content)

    @staticmethod
    def _turn_end_reason(finish_kind: FinishKind) -> str:
        return {
            "error": "error",
            "max_tokens": "max_token",
            "aborted": "aborted",
        }.get(finish_kind, "complete")


__all__ = ["BaseReactAgent"]
