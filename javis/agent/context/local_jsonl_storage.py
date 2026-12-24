from __future__ import annotations

import json
import re
from pathlib import Path
from pydantic import TypeAdapter

from ..type import SessionHeader, SessionType, AgentEvent

class LocalJSONLStorage:
    """Persist one session as a header line followed by AgentEvent lines."""

    _SUFFIX = "jsonl"

    _SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")

    _ENCODING_TYPE = "utf-8"

    _event_adapter = TypeAdapter(AgentEvent)
    def __init__(self, id: str, root: str | Path):
        self._id = id
        self._root = Path(root)

    def _path(self) -> Path:
        if not self._SESSION_ID_RE.fullmatch(self._id):
            raise ValueError(f"invalid session id: {self._id!r}")
        return self._root / f"{self._id}.{self._SUFFIX}"

    def load(self) -> tuple[SessionHeader, list[AgentEvent]] | None:
        """Load session from storage file (if exists).

        Returns (header, events) if the file exists, otherwise None.
        """
        path = self._path()
        if not path.exists():
            return None

        header: SessionHeader | None = None
        events: list[AgentEvent] = []

        with path.open("r", encoding=self._ENCODING_TYPE) as f:
            for lineno, raw in enumerate(f, 1):
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError as e:
                    raise ValueError(f"{path}:{lineno}: invalid JSON: {e}") from e

                if header is None:
                    if obj.get("type") != SessionType.header.value:
                        raise ValueError(
                            f"{path}:{lineno}: first line must be a header record, "
                            f"got type={obj.get('type')!r}"
                        )
                    header = SessionHeader.model_validate(obj)
                else:
                    events.append(self._event_adapter.validate_python(obj))

        if header is None:
            raise ValueError(f"{path}: empty file, missing header line")

        return header, events
        
    def create(self, header: SessionHeader) -> bool:
        """Create session in storage file."""
        if header.id != self._id:
            raise ValueError(
                f"header.id={header.id!r} does not match storage id={self._id!r}"
            )

        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)

        try:
            # "x" 模式: 文件已存在时抛 FileExistsError，保证创建是原子的、
            # 不会并发时互相覆盖。
            with path.open("x", encoding=self._ENCODING_TYPE) as f:
                f.write(header.model_dump_json())
                f.write("\n")
        except FileExistsError:
            return False
        return True
    def append(self, session_id: str, event: AgentEvent) -> None:
        """Append one event as a JSON line to the session file."""
        if session_id != self._id:
            raise ValueError(
                f"session id mismatch: got {session_id!r}, expected {self._id!r}"
            )

        path = self._path()
        if not path.exists():
            raise FileNotFoundError(f"session file does not exist: {path}")

        with path.open("a", encoding=self._ENCODING_TYPE) as f:
            f.write(event.model_dump_json())
            f.write("\n")
