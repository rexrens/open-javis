from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

from javis.agent.context.session.session_v2 import Session
from javis.agent.model.model import Model
from javis.agent.model.proto import (
    ContentBlock,
    FinishChunk,
    ReasoningDelta,
    TextBlock,
    TextDelta,
    ToolCallBlock,
    ToolCallDelta,
    ToolResultBlock,
    UsageChunk,
)
from javis.agent.model.request import Message, ModelRequest, Role
from javis.agent.tools.base import ToolExecutionContext, ToolRegister
from javis.agent.type import (
    AgentEvent,
    AssistantMessageEvent,
    ReasoningDeltaEvent,
    ReasoningEndEvent,
    ReasoningStartEvent,
    StepEndEvent,
    StepStartEvent,
    TextDeltaEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
    TurnEndEvent,
    TurnStartEvent,
    UserMessageEvent,
)
from javis.agent.type import (
    ContentBlock as EventContentBlock,
)
from javis.agent.type import (
    TextBlock as EventTextBlock,
)
from javis.agent.type import (
    ToolCallBlock as EventToolCallBlock,
)


def _session_to_model_message(
    history: list[dict[str, Any]],
    tools: list[dict[str, Any]],
) -> ModelRequest:
    messages: list[Message] = []
    for item in history:
        role = cast(Role, item["role"])
        if role == "tool":
            content: list[ContentBlock] = [
                ToolResultBlock(
                    tool_call_id=str(item["tool_call_id"]),
                    content=str(item.get("content", "")),
                    is_error=bool(item.get("is_error", False)),
                )
            ]
        else:
            text = str(item.get("content", ""))
            content = [TextBlock(text=text)] if text else []
            for call in item.get("tool_calls", []):
                content.append(
                    ToolCallBlock(
                        id=str(call["id"]),
                        name=str(call["name"]),
                        arguments=str(call.get("arguments", "")),
                    )
                )
            if not content:
                content = [TextBlock(text="")]
        messages.append(Message(role=role, content=content))

    return ModelRequest(
        messages=messages,
        tools=tools,
    )


class InboxBus:
    """Queue turn input and steering input for their respective boundaries."""

    def __init__(self) -> None:
        self.inbound_turn: asyncio.Queue[str] = asyncio.Queue()
        self.inbound_step: asyncio.Queue[str] = asyncio.Queue()

    def push_turn(self, prompt: str) -> None:
        self.inbound_turn.put_nowait(prompt)

    def push_step(self, prompt: str) -> None:
        self.inbound_step.put_nowait(prompt)

    def pop_next_turn(self) -> str | None:
        try:
            return self.inbound_turn.get_nowait()
        except asyncio.QueueEmpty:
            return None

    async def drain_next_steps(self) -> list[str]:
        prompts: list[str] = []
        while True:
            try:
                prompts.append(self.inbound_step.get_nowait())
            except asyncio.QueueEmpty:
                return prompts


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
        if max_steps < 1:
            raise ValueError("max_steps must be at least 1")
        self.model = model
        self.tools = tools
        self.persona = persona
        self.tokens = 0
        self._cwd = (Path.cwd() if workspace is None else Path(workspace)).expanduser().resolve()
        self._model = model
        self._tools = tools
        self._session = Session()
        self._inbox = InboxBus()
        self._event_queue: asyncio.Queue[AgentEvent] | None = None
        self._turn_index = 0
        self._event_index = 0
        self._task: asyncio.Task[None] | None = None
        self.max_steps = max_steps

    @property
    def turn(self) -> int:
        return self._turn_index

    @property
    def session(self) -> Session:
        return self._session

    async def _drive(self) -> None:
        try:
            lead = self._inbox.pop_next_turn()
            if lead is not None:
                await self._run_turn(lead)
        finally:
            if self._task is asyncio.current_task():
                self._task = None

    def _publish(self, event_type: type[Any], **payload: Any) -> AgentEvent:
        event = event_type(seq=self._event_index, **payload)
        self._event_index += 1
        if self._event_queue is not None:
            self._event_queue.put_nowait(event)
        return cast(AgentEvent, event)

    @staticmethod
    def _parse_tool_arguments(raw_arguments: str) -> dict[str, Any]:
        parsed = json.loads(raw_arguments or "{}")
        if not isinstance(parsed, dict):
            raise TypeError("tool arguments must be a JSON object")
        return parsed

    def _add_user_messages(self, prompts: list[str]) -> None:
        for prompt in prompts:
            self._session.add_message("user", prompt)
            self._publish(
                UserMessageEvent,
                content=(EventTextBlock(text=prompt),),
            )

    def _finish_tool(
        self,
        call_id: str,
        name: str,
        output: str,
        is_error: bool,
    ) -> None:
        self._session.add_message(
            "tool",
            output,
            tool_call_id=call_id,
            name=name,
            is_error=is_error,
        )
        self._publish(
            ToolCallResultEvent,
            call_id=call_id,
            name=name,
            output=output,
            is_error=is_error,
        )

    async def _run_tool(self, call: dict[str, str]) -> None:
        call_id = call["id"]
        name = call["name"]
        raw_arguments = call.get("arguments") or "{}"

        try:
            parsed = self._parse_tool_arguments(raw_arguments)
        except (json.JSONDecodeError, TypeError) as error:
            self._publish(
                ToolCallStartEvent,
                call_id=call_id,
                name=name,
                arguments={"_raw": raw_arguments},
            )
            self._finish_tool(call_id, name, str(error), True)
            return

        self._publish(
            ToolCallStartEvent,
            call_id=call_id,
            name=name,
            arguments=parsed,
        )

        tool = self._tools.get(name)
        if tool is None:
            self._finish_tool(
                call_id,
                name,
                f"unknown tool: {name}",
                True,
            )
            return

        try:
            tool_result = await tool(ToolExecutionContext(cwd=self._cwd), parsed)
        except Exception as error:  # noqa: BLE001 - normalize the tool boundary
            self._finish_tool(
                call_id,
                name,
                f"{type(error).__name__}: {error}",
                True,
            )
            return

        self._finish_tool(
            call_id,
            name,
            str(tool_result.output),
            tool_result.is_error,
        )

    async def _run_turn(self, lead: str) -> None:
        self._turn_index += 1
        turn = self._turn_index
        pending_prompts = [lead]
        step_index = 0
        step_open = False
        reasoning_open = False
        turn_ended = False

        try:
            self._publish(TurnStartEvent, turn=turn)
            while True:
                if step_index >= self.max_steps:
                    self._add_user_messages(pending_prompts)
                    pending_prompts = []
                    self._publish(
                        TurnEndEvent,
                        turn=turn,
                        reason="blocked",
                        reason_detail={"reason": "max_steps"},
                    )
                    turn_ended = True
                    return

                self._add_user_messages(pending_prompts)
                pending_prompts = []
                step_index += 1
                self._publish(
                    StepStartEvent,
                    turn=turn,
                    step=step_index,
                )
                step_open = True

                text_parts: list[str] = []
                tool_calls: dict[int, dict[str, str]] = {}
                finish_kind = "stop"
                finish_failure: dict[str, Any] | None = None
                request = _session_to_model_message(
                    self._session.get_history(),
                    tools=self._tools.schemas(),
                )
                try:
                    async for chunk in self._model.ainvoke_stream(request):
                        if isinstance(chunk, ReasoningDelta):
                            if not reasoning_open:
                                self._publish(ReasoningStartEvent)
                                reasoning_open = True
                            self._publish(
                                ReasoningDeltaEvent,
                                index=chunk.index,
                                text=chunk.text,
                            )
                        elif isinstance(chunk, TextDelta):
                            if reasoning_open:
                                self._publish(ReasoningEndEvent)
                                reasoning_open = False
                            text_parts.append(chunk.text)
                            self._publish(
                                TextDeltaEvent,
                                index=chunk.index,
                                text=chunk.text,
                            )
                        elif isinstance(chunk, ToolCallDelta):
                            if reasoning_open:
                                self._publish(ReasoningEndEvent)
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
                                chunk.usage.billed_input_tokens + chunk.usage.output_tokens
                            )
                        elif isinstance(chunk, FinishChunk):
                            finish_kind = chunk.reason.kind
                            if chunk.reason.failure is not None:
                                finish_failure = chunk.reason.failure.model_dump(mode="json")
                except Exception as error:  # noqa: BLE001 - model failures end this turn
                    if reasoning_open:
                        self._publish(ReasoningEndEvent)
                        reasoning_open = False
                    self._publish(
                        StepEndEvent,
                        turn=turn,
                        step=step_index,
                    )
                    step_open = False
                    pending_prompts.extend(await self._inbox.drain_next_steps())
                    self._add_user_messages(pending_prompts)
                    pending_prompts = []
                    self._publish(
                        TurnEndEvent,
                        turn=turn,
                        reason="error",
                        reason_detail={
                            "error_type": type(error).__name__,
                            "error": str(error),
                        },
                    )
                    turn_ended = True
                    return

                if reasoning_open:
                    self._publish(ReasoningEndEvent)
                    reasoning_open = False

                assistant_text = "".join(text_parts)
                calls: list[dict[str, str]] = []
                for index in sorted(tool_calls):
                    call = tool_calls[index]
                    if not call["id"]:
                        call["id"] = f"call_{turn}_{step_index}_{index}"
                    calls.append(call)

                terminal_finish = finish_kind in {
                    "error",
                    "aborted",
                    "max_tokens",
                }
                visible_calls = [] if terminal_finish else calls
                assistant_content: list[EventContentBlock] = []
                if assistant_text:
                    assistant_content.append(EventTextBlock(text=assistant_text))
                for call in visible_calls:
                    try:
                        arguments = self._parse_tool_arguments(call["arguments"])
                    except (json.JSONDecodeError, TypeError):
                        arguments = {"_raw": call["arguments"]}
                    assistant_content.append(
                        EventToolCallBlock(
                            call_id=call["id"],
                            name=call["name"],
                            arguments=arguments,
                        )
                    )

                if assistant_text or visible_calls:
                    assistant_kwargs: dict[str, Any] = {}
                    if visible_calls:
                        assistant_kwargs["tool_calls"] = visible_calls
                    self._session.add_message(
                        "assistant",
                        assistant_text,
                        **assistant_kwargs,
                    )
                    self._publish(
                        AssistantMessageEvent,
                        content=tuple(assistant_content),
                    )

                if visible_calls:
                    for call in visible_calls:
                        await self._run_tool(call)

                self._publish(
                    StepEndEvent,
                    turn=turn,
                    step=step_index,
                )
                step_open = False
                pending_prompts = await self._inbox.drain_next_steps()

                if terminal_finish:
                    reason = {
                        "error": "error",
                        "aborted": "aborted",
                        "max_tokens": "max_token",
                    }[finish_kind]
                    reason_detail: dict[str, Any] = {"finish_kind": finish_kind}
                    if finish_failure is not None:
                        reason_detail["failure"] = finish_failure
                    self._add_user_messages(pending_prompts)
                    pending_prompts = []
                    self._publish(
                        TurnEndEvent,
                        turn=turn,
                        reason=reason,
                        reason_detail=reason_detail,
                    )
                    turn_ended = True
                    return

                if visible_calls or pending_prompts:
                    continue

                self._publish(
                    TurnEndEvent,
                    turn=turn,
                    reason="complete",
                )
                turn_ended = True
                return
        except asyncio.CancelledError:
            if reasoning_open:
                self._publish(ReasoningEndEvent)
                reasoning_open = False
            if step_open:
                self._publish(
                    StepEndEvent,
                    turn=turn,
                    step=step_index,
                )
                step_open = False
            pending_prompts.extend(await self._inbox.drain_next_steps())
            self._add_user_messages(pending_prompts)
            if not turn_ended:
                self._publish(
                    TurnEndEvent,
                    turn=turn,
                    reason="aborted",
                    reason_detail={"reason": "cancelled"},
                )
            raise
        except Exception as error:  # noqa: BLE001 - close every unexpected turn
            if reasoning_open:
                self._publish(ReasoningEndEvent)
            if step_open:
                self._publish(
                    StepEndEvent,
                    turn=turn,
                    step=step_index,
                )
            pending_prompts.extend(await self._inbox.drain_next_steps())
            self._add_user_messages(pending_prompts)
            if not turn_ended:
                self._publish(
                    TurnEndEvent,
                    turn=turn,
                    reason="error",
                    reason_detail={
                        "error_type": type(error).__name__,
                        "error": str(error),
                    },
                )

    def run(self, prompt: str) -> AsyncIterator[AgentEvent]:
        if self._task is not None:
            self._inbox.push_step(prompt)
            return self._empty_events()

        self._inbox.push_turn(prompt)
        queue: asyncio.Queue[AgentEvent] = asyncio.Queue()
        self._event_queue = queue
        self._task = asyncio.create_task(
            self._drive(),
            name=f"driver:{self._session.id}",
        )
        return self._events(queue)

    async def _events(
        self,
        queue: asyncio.Queue[AgentEvent],
    ) -> AsyncIterator[AgentEvent]:
        try:
            while True:
                event = await queue.get()
                yield event
                if isinstance(event, TurnEndEvent):
                    return
        finally:
            if self._event_queue is queue:
                self._event_queue = None

    async def _empty_events(self) -> AsyncIterator[AgentEvent]:
        events: tuple[AgentEvent, ...] = ()
        for event in events:
            yield event


__all__ = ["BaseReactAgent"]
