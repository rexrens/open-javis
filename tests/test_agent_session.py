from __future__ import annotations

import json
from pathlib import Path

from javis.agent.context.session.session_bak import Session
from javis.agent.context.session.storage import LocalJSONLStorage
from javis.agent.type import (
    Message,
    SessionType,
    TextBlock,
    TextDeltaEvent,
    ToolCallBlock,
    ToolResultBlock,
    ToolCallResultEvent,
    ToolCallStartEvent,
)


def test_session_header_uses_current_wire_marker(tmp_path: Path) -> None:
    storage = LocalJSONLStorage(tmp_path / "sessions")
    session = Session.create(
        storage,
        cwd=str(tmp_path),
        model="scripted:test",
    )

    first_line = (storage.root / f"{session.id}.jsonl").read_text(
        encoding="utf-8"
    ).splitlines()[0]

    assert json.loads(first_line)["type"] == "session/header"
    assert SessionType.header.value == "session/header"


def test_session_persists_and_reloads_agent_events(tmp_path: Path) -> None:
    storage = LocalJSONLStorage(tmp_path / "sessions")
    session = Session.create(
        storage,
        cwd=str(tmp_path),
        model="scripted:test",
    )

    events = [
        session.start_turn(),
        session.add_user_message((TextBlock(text="hello"),)),
        session.start_step(),
        session.emit(TextDeltaEvent, index=0, text="hel"),
        session.emit(TextDeltaEvent, index=0, text="lo"),
        session.end_step(),
        session.end_turn(),
    ]

    assert [event.seq for event in events] == list(range(7))
    assert session.records == tuple(events)

    reopened = Session.open(storage, session.id)

    assert reopened.records == session.records
    assert reopened.messages() == [
        Message(
            role="user",
            content=(TextBlock(text="hello"),),
        ),
        Message(
            role="assistant",
            content=(TextBlock(text="hello"),),
        ),
    ]


def test_session_messages_are_derived_from_stream_events(tmp_path: Path) -> None:
    session = Session.create(
        LocalJSONLStorage(tmp_path / "sessions"),
        cwd=str(tmp_path),
        model="scripted:test",
    )
    session.start_turn()
    session.add_user_message((TextBlock(text="use echo"),))
    session.start_step()
    session.emit(TextDeltaEvent, index=0, text="checking")
    session.emit(
        ToolCallStartEvent,
        call_id="call_1",
        name="echo",
        arguments={"text": "hi"},
    )
    session.emit(
        ToolCallResultEvent,
        call_id="call_1",
        name="echo",
        output="hi",
    )
    session.end_step()

    assert session.messages() == [
        Message(
            role="user",
            content=(TextBlock(text="use echo"),),
        ),
        Message(
            role="assistant",
            content=(
                TextBlock(text="checking"),
                ToolCallBlock(
                    call_id="call_1",
                    name="echo",
                    arguments={"text": "hi"},
                ),
            ),
        ),
        Message(
            role="tool",
            content=(
                ToolResultBlock(
                    call_id="call_1",
                    name="echo",
                    content="hi",
                ),
            ),
        ),
    ]
