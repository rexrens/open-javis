from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import hashlib
import os
import re
import uuid
from datetime import datetime, timezone

from javis.agent.context import Session
from javis.agent.context.local_jsonl_storage import LocalJSONLStorage
from javis.agent.model.model import Model
from javis.agent.model.proto import (
    ContentBlock as ModelContentBlock,
    FinishChunk,
    ReasoningDelta,
    TextBlock as ModelTextBlock,
    TextDelta,
    ToolCallBlock as ModelToolCallBlock,
    ToolCallDelta,
    ToolResultBlock as ModelToolResultBlock,
    UsageChunk,
)
from javis.agent.model.request import Message, ModelRequest, Role
from javis.agent.tools.base import ToolExecutionContext, ToolRegister
from javis.agent.type import (
    AgentEvent,
    AssistantMessageEvent,
    ContentBlock as SessionContentBlock,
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




# Claude Code 的规则：保留 [A-Za-z0-9]，其余每个 UTF-16 码元变一个 "-"
_NON_ALNUM_RE = re.compile(r"[^A-Za-z0-9]")

_MAX_NAME_LEN = 200

_NO_CWD_DIR = "_no_cwd"

def encode_project_name(cwd: str | Path) -> str:
    """把工作目录路径编码成 Claude Code 风格的项目目录名。

    规则对齐 Claude Code：
      - 每个非 ASCII 字母/数字的字符 -> 一个 "-"
      - 按 UTF-16 码元计数（非 BMP 字符会变成两个 "-"）
      - 编码结果超过 200 字符时，截断到 200 并附加完整路径的哈希

    注意：这是有损编码，不可逆。"-" 可能原本是 "/", ".", "_" 或字面 "-"。
    """
    path_str = os.fspath(cwd)

    # Python 字符串按 code point 迭代，Claude 按 UTF-16 code unit。
    # 对 BMP 内字符（绝大多数中文、日文、标点）两者一致；
    # 对 emoji / 增补平面字符，UTF-16 是两个 code unit，这里显式展开。
    encoded_chars: list[str] = []
    for ch in path_str:
        if ch.isascii() and ch.isalnum():
            encoded_chars.append(ch)
        else:
            # 展开成 UTF-16 code units，每个非 alnum 都变 "-"
            units = ch.encode("utf-16-le", "surrogatepass")
            for i in range(0, len(units), 2):
                # 对每个 code unit 判断：如果是 ASCII alnum 保留，否则 "-"
                # 但非 ASCII 字符的 code unit 必然不是 ASCII alnum，所以全是 "-"
                encoded_chars.append("-")

    encoded = "".join(encoded_chars)

    if len(encoded) > _MAX_NAME_LEN:
        digest = hashlib.sha256(path_str.encode("utf-8")).hexdigest()[:8]
        encoded = f"{encoded[:_MAX_NAME_LEN]}-{digest}"

    return encoded


def project_dir_name(cwd: str | Path | None) -> str:
    """cwd → project 目录名；cwd 缺失时用哨兵目录。"""
    if cwd is None:
        return _NO_CWD_DIR

    s = os.fspath(cwd).strip()
    if not s:
        return _NO_CWD_DIR

    # 相对路径语义不稳（隐含依赖进程启动目录），拒绝
    if not os.path.isabs(s):
        raise ValueError(
            f"cwd must be an absolute path, got {s!r}; "
            "pass None for a session without a working directory"
        )

    return encode_project_name(s)

def session_path(
    cwd: str | Path | None,
    root: str | Path,
    *,
    profile: str = "default",
    parent_id: str | None = None,
    now: datetime | None = None,
) -> tuple[Path, str]:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    ts = now.strftime("%Y%m%dT%H%M%SZ")
    rand = uuid.uuid4().hex[:8]

    if parent_id:
        parent_fp = hashlib.sha256(parent_id.encode("utf-8")).hexdigest()[:6]
        sid = f"javis-{ts}-{rand}-f{parent_fp}"
    else:
        sid = f"javis-{ts}-{rand}"

    path = (
        Path(root)                     # ~/.javis
        / profile                      # default
        / "sessions"
        / project_dir_name(cwd)        # 编码后的 cwd，或 "_no_cwd"
    )
    return path, sid
def _session_to_model_message(
    history: list[dict[str, Any]],
    tools: list[dict[str, Any]],
) -> ModelRequest:
    messages: list[Message] = []
    for item in history:
        role = cast(Role, item["role"])
        if role == "tool":
            content: list[ModelContentBlock] = [
                ModelToolResultBlock(
                    tool_call_id=str(item["tool_call_id"]),
                    content=str(item.get("content", "")),
                    is_error=bool(item.get("is_error", False)),
                )
            ]
        else:
            text = str(item.get("content", ""))
            content = [ModelTextBlock(text=text)] if text else []
            for call in item.get("tool_calls", []):
                content.append(
                    ModelToolCallBlock(
                        id=str(call["id"]),
                        name=str(call["name"]),
                        arguments=str(call.get("arguments", "")),
                    )
                )
            if not content:
                content = [ModelTextBlock(text="")]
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
        workspace: Path | str,
        persona: str = "default",
        max_steps: int = 50,
        cwd: Path | str | None = None,
    ) -> None:
        if max_steps < 1:
            raise ValueError("max_steps must be at least 1")
        self.model = model
        self.tools = tools
        self.persona = persona
        self.tokens = 0
        self._cwd = cwd
        self._workspace = workspace
        self._model = model
        self._tools = tools
        self._session = Session()
        self._inbox = InboxBus()
        self._event_queue: asyncio.Queue[AgentEvent] | None = None
        self._turn_index = 0
        self._event_index = 0
        self._task: asyncio.Task[None] | None = None
        self.max_steps = max_steps

        path, id = session_path(self._cwd, workspace)

        print(f"session path: {path}, session id: {id}")
        self._storage = LocalJSONLStorage(id=id, root=path)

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

    def _push_event(self, event: AgentEvent) -> None:
        """Publish an event to the event queue."""
        if self._event_queue :
            self._event_queue.put_nowait(event)
            
    @staticmethod
    def _parse_tool_arguments(raw_arguments: str) -> dict[str, Any]:
        parsed = json.loads(raw_arguments or "{}")
        if not isinstance(parsed, dict):
            raise TypeError("tool arguments must be a JSON object")
        return parsed

    def _add_user_messages(self, prompts: list[str]) -> None:
        for prompt in prompts:
            self._session.add_message("user", prompt)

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
        self._push_event(
            ToolCallResultEvent(
                seq=1,
            call_id=call_id,
            name=name,
            output=output,
            is_error=is_error,)
        )

    async def _run_tool(self, call: dict[str, str]) -> None:
        call_id = call["id"]
        name = call["name"]
        raw_arguments = call.get("arguments") or "{}"

        try:
            parsed = self._parse_tool_arguments(raw_arguments)
        except (json.JSONDecodeError, TypeError) as error:
            self._push_event(
                ToolCallStartEvent(
                seq=1,
                call_id=call_id,
                name=name,
                arguments={"_raw": raw_arguments},)
            )
            self._finish_tool(call_id, name, str(error), True)
            return

        self._push_event(
            ToolCallStartEvent(
            seq=1,
            call_id=call_id,
            name=name,
            arguments=parsed,
        ))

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
            self._push_event(TurnStartEvent(seq=1, turn=turn))
            
            while True:
                
                #TODO: exceed max turn

                self._add_user_messages(pending_prompts)
                pending_prompts = []
                step_index += 1

                self._push_event(StepStartEvent(seq=1, turn=turn, step=step_index))
                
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
                                
                                self._push_event(ReasoningStartEvent(seq=1))
                                reasoning_open = True
                            self._push_event(
                                ReasoningDeltaEvent(
                                seq=1,
                                index=chunk.index,
                                text=chunk.text)
                            )
                        elif isinstance(chunk, TextDelta):
                            if reasoning_open:
                                self._push_event(ReasoningEndEvent(seq=1))
                                reasoning_open = False
                            text_parts.append(chunk.text)
                            self._push_event(TextDeltaEvent(seq=1,index=chunk.index,
                                                            text=chunk.text))

                        elif isinstance(chunk, ToolCallDelta):
                            if reasoning_open:
                                self._push_event(ReasoningEndEvent(seq=1))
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
                        self._push_event(ReasoningEndEvent(seq=1))
                        
                        reasoning_open = False
                    self._push_event(StepEndEvent(seq=1,turn=turn,step=step_index))
                    
                    step_open = False
                    pending_prompts.extend(await self._inbox.drain_next_steps())
                    self._add_user_messages(pending_prompts)
                    pending_prompts = []
                    self._push_event(
                        TurnEndEvent(seq =1, turn=turn, reason="error", reason_detail={
                                                                        "error_type": type(error).__name__,
                                                                        "error": str(error),
                                                                    }))
  
                    
                    turn_ended = True
                    return

                if reasoning_open:
                    self._push_event(ReasoningEndEvent(seq=1))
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
                assistant_content: list[SessionContentBlock] = []
                if assistant_text:
                    assistant_content.append(SessionTextBlock(text=assistant_text))
                for call in visible_calls:
                    try:
                        arguments = self._parse_tool_arguments(call["arguments"])
                    except (json.JSONDecodeError, TypeError):
                        arguments = {"_raw": call["arguments"]}
                    assistant_content.append(
                        SessionToolCallBlock(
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
                    self._push_event(
                        AssistantMessageEvent(
                            seq=1,
                            content=tuple(assistant_content),
                        )
                    )

                if visible_calls:
                    for call in visible_calls:
                        await self._run_tool(call)

                self._push_event(
                    StepEndEvent(seq=1,
                    turn=turn,
                    step=step_index,
                ))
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
                    self._push_event(
                        TurnEndEvent(seq=1,
                        turn=turn,
                        reason=reason,
                        reason_detail=reason_detail)
                    )
                    turn_ended = True
                    return

                if visible_calls or pending_prompts:
                    continue

                self._push_event(
                    TurnEndEvent(seq=1,
                    turn=turn,
                    reason="complete",
                ))
                turn_ended = True
                return
        except asyncio.CancelledError:
            if reasoning_open:
                self._push_event(ReasoningEndEvent(seq=1))
                reasoning_open = False
            if step_open:
                self._push_event(
                    StepEndEvent(seq=1,
                    turn=turn,
                    step=step_index)
                )
                step_open = False
            pending_prompts.extend(await self._inbox.drain_next_steps())
            self._add_user_messages(pending_prompts)
            if not turn_ended:
                self._push_event(
                    TurnEndEvent(
                        seq=1,
                    turn=turn,
                    reason="aborted",
                    reason_detail={"reason": "cancelled"},
                ))
            raise
        except Exception as error:  # noqa: BLE001 - close every unexpected turn
            if reasoning_open:
                self._push_event(ReasoningEndEvent(seq=1))
            if step_open:
                self._push_event(
                    StepEndEvent(seq=1,
                    turn=turn,
                    step=step_index,
                ))
            pending_prompts.extend(await self._inbox.drain_next_steps())
            self._add_user_messages(pending_prompts)
            if not turn_ended:
                self._push_event(
                    TurnEndEvent(seq=1,
                    turn=turn,
                    reason="error",
                    reason_detail={
                        "error_type": type(error).__name__,
                        "error": str(error),
                    },)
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
