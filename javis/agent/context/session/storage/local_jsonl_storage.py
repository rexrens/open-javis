from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from ....type import AgentEvent, SessionHeader, SessionType

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


class SessionStorageError(Exception):
    pass


class SessionNotFoundError(SessionStorageError):
    pass


class SessionAlreadyExistsError(SessionStorageError):
    pass


def _header_from_dict(data: dict[str, Any]) -> SessionHeader:
    data = dict(data)
    data.pop("type", None)
    known = set(SessionHeader.model_fields)
    extra = dict(data.pop("extra", {}) or {})
    unknown = {key: value for key, value in data.items() if key not in known}
    known_data = {key: value for key, value in data.items() if key in known}
    if unknown:
        extra.update(unknown)
    known_data["extra"] = extra
    return SessionHeader.model_validate(known_data)


class LocalJSONLStorage:
    """Persist one session as a header line followed by AgentEvent lines."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, session_id: str) -> Path:
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise ValueError(f"invalid session id: {session_id!r}")
        return self.root / f"{session_id}.jsonl"

    def exists(self, session_id: str) -> bool:
        return self._path(session_id).is_file()

    def list_ids(self) -> list[str]:
        return sorted(path.stem for path in self.root.glob("*.jsonl"))

    def create(self, header: SessionHeader, enforce: bool = True) -> None:
        path = self._path(header.id)
        try:
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(header.model_dump_json())
                stream.write("\n")
        except FileExistsError:
            if enforce:
                raise SessionAlreadyExistsError(
                    f"session {header.id} already exists"
                ) from None

    def read_header(self, session_id: str) -> SessionHeader:
        path = self._path(session_id)
        try:
            with path.open("r", encoding="utf-8") as stream:
                first = stream.readline()
        except FileNotFoundError:
            raise SessionNotFoundError(f"session {session_id} not found") from None
        if not first.strip():
            raise SessionStorageError(f"session {session_id} has empty file")
        data = json.loads(first)
        if data.get("type") != SessionType.header.value:
            raise SessionStorageError(f"session {session_id} missing header")
        return _header_from_dict(data)

    def append(self, session_id: str, event: AgentEvent) -> None:
        path = self._path(session_id)
        if not path.is_file():
            raise SessionNotFoundError(f"session {session_id} not found")
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(event.model_dump_json())
            stream.write("\n")

    def iter_records(self, session_id: str) -> Iterator[AgentEvent]:
        event_reader = TypeAdapter(AgentEvent)
        path = self._path(session_id)
        try:
            with path.open("r", encoding="utf-8") as stream:
                header = stream.readline()
                if not header.strip():
                    raise SessionStorageError(
                        f"session {session_id} has empty file"
                    )
                header_data = json.loads(header)
                if header_data.get("type") != SessionType.header.value:
                    raise SessionStorageError(f"session {session_id} missing header")
                for line in stream:
                    if line.strip():
                        yield event_reader.validate_json(line)
        except FileNotFoundError:
            raise SessionNotFoundError(f"session {session_id} not found") from None

    def read_records(self, session_id: str) -> list[AgentEvent]:
        return list(self.iter_records(session_id))

    def delete(self, session_id: str) -> None:
        try:
            self._path(session_id).unlink()
        except FileNotFoundError:
            raise SessionNotFoundError(f"session {session_id} not found") from None
