from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

from javis.agent.agent.protocol import (
    AgentEvent,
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
    Session,
)
from javis.agent.context.session.session import (
    Message as SessionMessage,
)
from javis.agent.context.session.session import (
    ReasoningBlock as SessionReasoningBlock,
)
from javis.agent.context.session.session import (
    TextBlock as SessionTextBlock,
)
from javis.agent.context.session.session import (
    ToolCallBlock as SessionToolCallBlock,
)
from javis.agent.model.model import Model
from javis.agent.model.proto import (
    ContentBlock,
    FinishChunk,
    FinishKind,
    ReasoningBlock,
    ReasoningDelta,
    TextBlock,
    TextDelta,
    ToolCallBlock,
    ToolCallDelta,
    ToolResultBlock,
    UsageChunk,
)
from javis.agent.model.request import Message, ModelRequest
from javis.agent.tools.base import ToolExecutionContext, ToolRegister


class BaseReactAgent:
    """A ReAct agent backed by a streaming model.

    ``run()`` consumes ``Model.ainvoke_stream()`` and forwards each model delta as a
    session event. A turn contains one or more steps; tool calls are executed and
    persisted to the session before the next model step starts.
    """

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
        self.turn = 0
        self.tools = tools
        self.max_steps = max_steps
        self._seq = 0
        self._cwd = Path(workspace) if workspace is not None else Path.cwd()
        self._session = Session.create(
            LocalJSONLStorage(self._cwd / ".javis" / "sessions"),
            cwd=str(self._cwd),
            model=f"{getattr(model, 'provider', 'unknown')}:{model.model}",
            source="cli",
        )

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    async def run(self, prompt: str) -> AsyncIterator[AgentEvent]:
        self.turn += 1
        self._session.start_turn()
        user_message = Message.user(prompt)
        self._persist_message(user_message)

        yield TurnStartEvent(
            seq=self._next_seq(),
            data={"turn": self.turn, "prompt": prompt},
        )

        for _step in range(self.max_steps):
            self._session.start_step()
            yield StepStartEvent(seq=self._next_seq())

            reasoning_parts: list[str] = []
            text_parts: list[str] = []
            tool_calls: dict[int, dict[str, str]] = {}
            reasoning_open = False
            finish_kind: FinishKind = "stop"

            request = ModelRequest(
                messages=self._model_messages(),
                tools=self.tools.schemas(),
            )
            async for chunk in self.model.ainvoke_stream(request):
                if isinstance(chunk, ReasoningDelta):
                    if not reasoning_open:
                        yield ReasoningStartEvent()
                        reasoning_open = True
                    reasoning_parts.append(chunk.text)
                    yield ReasoningDeltaEvent(data={"text": chunk.text})
                elif isinstance(chunk, TextDelta):
                    if reasoning_open:
                        yield ReasoningEndEvent()
                        reasoning_open = False
                    text_parts.append(chunk.text)
                    yield TextDeltaEvent(data={"text": chunk.text})
                elif isinstance(chunk, ToolCallDelta):
                    if reasoning_open:
                        yield ReasoningEndEvent()
                        reasoning_open = False
                    call = tool_calls.setdefault(
                        chunk.index,
                        {"id": "", "name": "", "arguments": ""},
                    )
                    call["id"] = chunk.id or call["id"]
                    if chunk.name:
                        call["name"] += chunk.name
                    call["arguments"] += chunk.arguments_delta
                elif isinstance(chunk, UsageChunk):
                    self.tokens += (
                        chunk.usage.billed_input_tokens + chunk.usage.output_tokens
                    )
                elif isinstance(chunk, FinishChunk):
                    finish_kind = chunk.reason.kind

            if reasoning_open:
                yield ReasoningEndEvent()

            self._append_assistant(reasoning_parts, text_parts, tool_calls)

            if finish_kind in {"error", "max_tokens", "aborted"}:
                self._session.end_step()
                yield StepEndEvent(seq=self._next_seq())
                self._session.end_turn(self._turn_end_reason(finish_kind))
                yield TurnEndEvent(seq=self._next_seq())
                return

            if tool_calls and finish_kind != "stop":
                for call in (tool_calls[index] for index in sorted(tool_calls)):
                    async for event in self._run_tool(call):
                        yield event
                self._session.end_step()
                yield StepEndEvent(seq=self._next_seq())
                continue

            self._session.end_step()
            yield StepEndEvent(seq=self._next_seq())
            self._session.end_turn()
            yield TurnEndEvent(seq=self._next_seq())
            return

        self._session.end_turn("blocked", reason="max_steps")
        yield TurnEndEvent(seq=self._next_seq())

    def _append_assistant(
        self,
        reasoning_parts: list[str],
        text_parts: list[str],
        tool_calls: dict[int, dict[str, str]],
    ) -> None:
        content: list[ContentBlock] = []
        reasoning = "".join(reasoning_parts)
        if reasoning:
            content.append(ReasoningBlock(text=reasoning))
        text = "".join(text_parts)
        if text:
            content.append(TextBlock(text=text))
        for index in sorted(tool_calls):
            call = tool_calls[index]
            content.append(
                ToolCallBlock(
                    id=call["id"],
                    name=call["name"],
                    arguments=call["arguments"],
                )
            )
        message = Message(role="assistant", content=content)
        self._persist_message(message)

    async def _run_tool(self, call: dict[str, str]) -> AsyncIterator[AgentEvent]:
        call_id = call["id"]
        name = call["name"]
        raw_arguments = call["arguments"] or "{}"

        try:
            arguments = json.loads(raw_arguments)
            if not isinstance(arguments, dict):
                raise TypeError("tool arguments must be a JSON object")
        except (json.JSONDecodeError, TypeError) as parse_error:
            yield ToolCallErrorEvent(
                data={
                    "id": call_id,
                    "name": name,
                    "error": str(parse_error),
                    "arguments": raw_arguments,
                }
            )
            self._append_tool_result(call_id, name, str(parse_error), is_error=True)
            return

        yield ToolCallStartEvent(
            data={"id": call_id, "name": name, "arguments": arguments}
        )

        tool = self.tools.get(name)
        if tool is None:
            tool_error = f"unknown tool: {name}"
            yield ToolCallErrorEvent(
                data={"id": call_id, "name": name, "error": tool_error}
            )
            self._append_tool_result(call_id, name, tool_error, is_error=True)
            return

        try:
            result = await tool(
                ToolExecutionContext(cwd=self._cwd),
                arguments,
            )
        except Exception as tool_error:  # noqa: BLE001 - tool boundary normalizes failures
            error = f"{type(tool_error).__name__}: {tool_error}"
            yield ToolCallErrorEvent(
                data={"id": call_id, "name": name, "error": error}
            )
            self._append_tool_result(call_id, name, error, is_error=True)
            return

        if result.is_error:
            yield ToolCallErrorEvent(
                data={"id": call_id, "name": name, "error": result.output}
            )
        else:
            yield ToolCallEndEvent(
                data={
                    "id": call_id,
                    "name": name,
                    "output": result.output,
                    "is_error": False,
                }
            )
        self._append_tool_result(
            call_id,
            name,
            result.output,
            is_error=result.is_error,
        )

    def _append_tool_result(
        self,
        call_id: str,
        name: str,
        output: str,
        *,
        is_error: bool,
    ) -> None:
        message = Message(
            role="tool",
            content=[
                ToolResultBlock(
                    tool_call_id=call_id,
                    content=output,
                    is_error=is_error,
                )
            ],
        )
        self._persist_message(message, tool_name=name)

    @staticmethod
    def _turn_end_reason(finish_kind: FinishKind) -> str:
        return {
            "error": "error",
            "max_tokens": "max_token",
            "aborted": "aborted",
        }.get(finish_kind, "complete")

    def _persist_message(self, message: Message, *, tool_name: str | None = None) -> None:
        self._session.add_message(self._to_session_message(message, tool_name=tool_name))

    def _model_messages(self) -> list[Message]:
        return [
            self._from_session_message(message) for message in self._session.messages()
        ]

    @staticmethod
    def _from_session_message(message: SessionMessage) -> Message:
        if message.role == "tool_result":
            text_blocks = [
                block.text
                for block in message.content
                if isinstance(block, SessionTextBlock)
            ]
            result = ToolResultBlock(
                tool_call_id=message.call_id or "",
                content="".join(text_blocks),
                is_error=message.is_error,
            )
            return Message(role="tool", content=[result])

        content: list[ContentBlock] = []
        for block in message.content:
            if isinstance(block, SessionTextBlock):
                content.append(TextBlock(text=block.text))
            elif isinstance(block, SessionReasoningBlock):
                content.append(ReasoningBlock(text=block.text))
            elif isinstance(block, SessionToolCallBlock):
                content.append(
                    ToolCallBlock(
                        id=block.call_id,
                        name=block.name,
                        arguments=json.dumps(
                            block.arguments,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    )
                )
        return Message(role=message.role, content=content)

    @staticmethod
    def _to_session_message(
        message: Message,
        *,
        tool_name: str | None = None,
    ) -> SessionMessage:
        if message.role == "tool":
            result = next(
                block
                for block in message.content
                if isinstance(block, ToolResultBlock)
            )
            return SessionMessage(
                role="tool_result",
                content=(SessionTextBlock(text=result.content),),
                call_id=result.tool_call_id,
                name=tool_name,
                is_error=result.is_error,
            )

        content = []
        for block in message.content:
            if isinstance(block, TextBlock):
                content.append(SessionTextBlock(text=block.text))
            elif isinstance(block, ReasoningBlock):
                content.append(SessionReasoningBlock(text=block.text))
            elif isinstance(block, ToolCallBlock):
                try:
                    arguments = json.loads(block.arguments or "{}")
                except json.JSONDecodeError:
                    arguments = {"_raw": block.arguments}
                if not isinstance(arguments, dict):
                    arguments = {"_raw": block.arguments}
                content.append(
                    SessionToolCallBlock(
                        call_id=block.id,
                        name=block.name,
                        arguments=arguments,
                    )
                )

        return SessionMessage(role=message.role, content=tuple(content))
