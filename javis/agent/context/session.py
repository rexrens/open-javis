from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any


class Session:
    """In-memory session view backed by an append-only AgentEvent log."""

    def __init__(self) -> None:

        self._seq = 0
        self._turn = 0
        self._step = 0
        self._closed = False

        self._id: str = uuid.uuid4().hex
        self._messages: list[dict[str, Any]] = []
        self._create_time = datetime.now(UTC)

    @property
    def id(self) -> str:
        return self._id

    def add_message(self, role: str, content: str, **kwargs: Any) -> None:
        msg = {
            "role": role,
            "content": content,
            "timestamp": datetime.now(UTC).isoformat(),
            **kwargs,
        }
        self._messages.append(msg)

    def get_history(self) -> list[dict[str, Any]]:
        return self._messages

    def clear(self) -> None:
        self._messages.clear()
        self.create_time = datetime.now(UTC)


class SessionManager:
    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}


__all__ = ["Session", "SessionManager"]
