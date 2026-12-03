"""Interactive xli terminal UI for open-javis.

Each launch creates its own UI and Context. Slash commands are registered on that
UI instance before ``run()`` starts, and prompt handlers close over the same instance.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import AbstractContextManager
from pathlib import Path

from dotenv import load_dotenv

from javis.agent.agent.agent import BaseReactAgent
from javis.agent.model.model import Model
from javis.agent.model.openai.openai_chat import OpenAIChat
from javis.agent.tools.base import ToolRegister
from javis.agent.tools.buildin.workspace import WorkspaceToolSet
from javis.agent.type import (
    AgentEvent,
    ReasoningDeltaEvent,
    ReasoningEndEvent,
    ReasoningStartEvent,
    TextDeltaEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
    TurnEndEvent,
)

from . import xli
from .commands import register_build_in_command
from .context import Context

__version__ = "0.1.0"


def _sync_status(ui: xli.UI[Context]) -> None:
    ctx = ui.context
    model = getattr(ctx.agent.model, "model", str(ctx.agent.model))
    ui.status.set(
        model=model,
        persona=ctx.agent.persona,
        session=ctx.session_id,
        turn=str(ctx.agent.turn),
        tokens=str(ctx.agent.tokens),
    )


async def _render_turn(
    ui: xli.UI[Context],
    ctx: Context,
    events: AsyncIterator[AgentEvent],
) -> None:
    """Render one agent turn, preserving the model's real streaming boundaries."""
    output: xli.Streaming | None = None
    stream: AbstractContextManager[xli.Streaming] | None = None
    reasoning_parts: list[str] = []
    tool_cards: dict[str, xli.Cell] = {}

    def close_stream() -> None:
        nonlocal output, stream
        if stream is not None:
            stream.__exit__(None, None, None)
        output = None
        stream = None

    try:
        async for event in events:
            if isinstance(event, TextDeltaEvent):
                if output is None:
                    stream = ui.streaming("assistant")
                    output = stream.__enter__()
                output.write(event.text)

            elif isinstance(event, ReasoningStartEvent):
                close_stream()
                reasoning_parts = []

            elif isinstance(event, ReasoningDeltaEvent):
                reasoning_parts.append(event.text)

            elif isinstance(event, ReasoningEndEvent):
                if reasoning_parts:
                    ui.reasoning("".join(reasoning_parts))
                reasoning_parts = []

            elif isinstance(event, ToolCallStartEvent):
                close_stream()
                tool_cards[event.call_id] = ui.tool(
                    event.name or "tool",
                    status="running",
                    args=event.arguments,
                )

            elif isinstance(event, ToolCallResultEvent):
                close_stream()
                card = tool_cards.pop(event.call_id, None)
                if card is None:
                    card = ui.tool(
                        event.name or "tool",
                        args=None,
                        status="running",
                    )
                if event.is_error:
                    card.update(
                        status="error",
                        error=event.output or "tool failed",
                    )
                else:
                    card.update(status="done", output=event.output)

            elif isinstance(event, TurnEndEvent):
                close_stream()
                _sync_status(ui)
    finally:
        close_stream()


async def cleanup() -> None:
    await asyncio.sleep(0)


def _build_model() -> Model:
    """Build the real streaming model from environment configuration."""
    load_dotenv()
    api_key = (
        os.getenv("OPENAI_API_KEY")
        or os.getenv("DEEPSEEK_API_KEY")
        or os.getenv("CORECODER_API_KEY")
    )
    base_url = (
        os.getenv("OPENAI_BASE_URL")
        or os.getenv("DEEPSEEK_BASE_URL")
        or os.getenv("CORECODER_BASE_URL")
        or "https://api.openai.com/v1"
    )
    model_name = (
        os.getenv("OPENAI_MODEL")
        or os.getenv("DEEPSEEK_MODEL_NAME")
        or os.getenv("CORECODER_MODEL")
        or "gpt-4o-mini"
    )
    return OpenAIChat(
        model=model_name,
        api_key=api_key,
        base_url=base_url,
        timeout=60,
    )


def _create_default_tool() -> ToolRegister:
    return ToolRegister(WorkspaceToolSet())


def _create_ui(
    *,
    model: Model | None = None,
    tools: ToolRegister | None = None,
    workspace: Path | None = None,
) -> xli.UI[Context]:
    cwd = (workspace or Path.cwd()).resolve()
    agent = BaseReactAgent(
        model=model or _build_model(),
        tools=tools if tools is not None else _create_default_tool(),
        workspace=cwd,
    )
    ui = xli.UI(
        context=Context(
            agent=agent,
            session_id=agent.session.id,
        ),
        title="open-javis",
        status_fields=["model", "persona", "session", "turn", "tokens"],
        pet="owl",
    )
    register_build_in_command(ui)
    return ui


def launch_cli(workspace: str) -> None:
    ui = _create_ui(workspace=Path(workspace).resolve())

    async def reply(prompt: str) -> None:
        ctx = ui.context
        await _render_turn(ui, ctx, ctx.agent.run(prompt))

    ui.on_prompt(reply)
    ui.on_interrupt(cleanup)
    _sync_status(ui)

    try:
        ui.run()
    finally:
        print("Bye")
