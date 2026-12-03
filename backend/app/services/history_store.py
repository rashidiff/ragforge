"""Durable single-process canonical JSONL archive; never normalize message content."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from uuid import uuid4

_LOCKS: dict[str, RLock] = {}
_GUARD = RLock()


class HistoryCorruptionError(RuntimeError):
    pass


class HistoryStore:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _GUARD:
            self.lock = _LOCKS.setdefault(str(self.path), RLock())
        self._by_chat: dict[str, list[tuple[int, int, int]]] = {}
        self._by_message: dict[str, dict] = {}
        self._sequence = 0
        self.recover()

    def _rebuild_index(self, data: bytes) -> None:
        """Build recoverable offsets from the canonical LF-delimited archive."""
        self._by_chat, self._by_message, self._sequence = {}, {}, 0
        offset = 0
        # JSONL is framed by byte LF, never by Python's Unicode-aware splitlines().
        for line in data.split(b"\n"):
            if not line:
                offset += 1
                continue
            record = json.loads(line)
            self._sequence += 1
            record.setdefault("metadata", {}).setdefault("sequence", self._sequence)
            self._by_chat.setdefault(record.get("chat_id"), []).append(
                (self._sequence, offset, len(line))
            )
            message_id = record.get("message_id")
            if message_id:
                self._by_message[message_id] = record
            offset += len(line) + 1

    def recover(self):
        with self.lock:
            if not self.path.exists():
                return
            data = self.path.read_bytes()
            offset = 0
            for line in data.split(b"\n"):
                if not line and offset == len(data):
                    break
                framed = line + b"\n"
                if offset + len(framed) > len(data):
                    quarantine = self.path.with_name(self.path.name + ".partial-" + str(uuid4()))
                    with quarantine.open("xb") as out:
                        out.write(data[offset:])
                        out.flush()
                        os.fsync(out.fileno())
                    with self.path.open("r+b") as out:
                        out.truncate(offset)
                        out.flush()
                        os.fsync(out.fileno())
                    data = data[:offset]
                    break
                try:
                    value = json.loads(line)
                    if not isinstance(value, dict):
                        raise TypeError("record is not an object")
                except (ValueError, TypeError, UnicodeError) as exc:
                    raise HistoryCorruptionError(
                        "Archive contains corrupt complete records; restore a backup."
                    ) from exc
                offset += len(framed)
            self._rebuild_index(data)

    def records(self, chat_id=None):
        with self.lock:
            if not self.path.exists():
                return []
            if chat_id is None:
                return [json.loads(line) for line in self.path.read_bytes().split(b"\n") if line]
            data = self.path.read_bytes()
            return [
                json.loads(data[offset : offset + length])
                for _, offset, length in self._by_chat.get(chat_id, [])
            ]

    def page(self, chat_id: str, limit: int, before_sequence: int | None = None):
        if not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        with self.lock:
            entries = self._by_chat.get(chat_id, [])
            if before_sequence is not None:
                entries = [entry for entry in entries if entry[0] < before_sequence]
            selected = entries[-limit:]
            data = self.path.read_bytes() if selected else b""
            messages = [
                json.loads(data[offset : offset + length]) for _, offset, length in selected
            ]
            has_more = len(entries) > len(selected)
            return messages, has_more, (selected[0][0] if has_more else None)

    def append_record(self, record):
        with self.lock, self.path.open("ab") as out:
            encoded = json.dumps(record, ensure_ascii=False, allow_nan=False).encode("utf-8")
            offset = out.tell()
            out.write(encoded + b"\n")
            out.flush()
            os.fsync(out.fileno())
        self._sequence += 1
        record.setdefault("metadata", {}).setdefault("sequence", self._sequence)
        self._by_chat.setdefault(record.get("chat_id"), []).append(
            (self._sequence, offset, len(encoded))
        )
        if record.get("message_id"):
            self._by_message[record["message_id"]] = record
        return record

    def append_message(
        self, chat_id, request_id, role, content, *, completed=True, message_id=None, metadata=None
    ):
        if role not in {"user", "assistant"} or not isinstance(content, str):
            raise ValueError("Invalid message")
        with self.lock:
            message_id = message_id or str(uuid4())
            prior = self._by_message.get(message_id)
            if prior:
                if (
                    prior.get("chat_id"),
                    prior.get("role"),
                    prior.get("content"),
                    prior.get("completed"),
                ) != (chat_id, role, content, completed):
                    raise ValueError("Message ID already belongs to different content")
                return prior
            return self.append_record(
                {
                    "event_id": str(uuid4()),
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "request_id": request_id,
                    "role": role,
                    "content": content,
                    "completed": completed,
                    "created_at": datetime.now(UTC).isoformat(),
                    "metadata": {**(metadata or {}), "sequence": self._sequence + 1},
                }
            )
