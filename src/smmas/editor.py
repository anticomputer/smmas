"""Read and mutate ``events.jsonl`` for a Copilot CLI session.

The Copilot CLI persists every conversational event - user messages,
assistant messages, tool calls, hooks - to an append-only ``events.jsonl``
inside the session directory. Editing the last assistant response means
locating the most recent ``assistant.message`` event whose ``data.content``
field is non-empty and rewriting that single line in place.

We deliberately keep the line-by-line layout intact: every other event
record is round-tripped byte-for-byte so that downstream consumers (the CLI
itself, summarisers, the global session-store) keep working.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional


ASSISTANT_EVENT = "assistant.message"
DEFAULT_BACKUP_SUFFIX = ".bak"


@dataclass(frozen=True)
class AssistantMessage:
    """A parsed ``assistant.message`` event with enough info to mutate it."""

    line_index: int
    message_id: str
    turn_id: Optional[str]
    interaction_id: Optional[str]
    content: str
    has_tool_requests: bool
    has_reasoning: bool
    timestamp: Optional[str]
    raw: dict


@dataclass(frozen=True)
class EditResult:
    """Result of a mutation - useful for callers and the CLI."""

    events_path: Path
    backup_path: Path
    message_id: str
    line_index: int
    previous_content: str
    new_content: str
    stripped_reasoning: bool


def _read_lines(events_path: Path) -> list[str]:
    if not events_path.is_file():
        raise FileNotFoundError(f"events file not found: {events_path}")
    with events_path.open("r", encoding="utf-8") as fh:
        return fh.readlines()


def iter_assistant_messages(events_path: Path) -> Iterator[AssistantMessage]:
    """Yield every ``assistant.message`` record in ``events.jsonl``.

    Lines that fail to parse are skipped silently - the CLI itself is the
    authority for the file's structure and we never want to crash on a
    partially-written tail line.
    """
    for idx, raw_line in enumerate(_read_lines(events_path)):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") != ASSISTANT_EVENT:
            continue
        data = obj.get("data") or {}
        yield AssistantMessage(
            line_index=idx,
            message_id=str(data.get("messageId", "")),
            turn_id=data.get("turnId"),
            interaction_id=data.get("interactionId"),
            content=data.get("content") or "",
            has_tool_requests=bool(data.get("toolRequests")),
            has_reasoning=bool(data.get("reasoningOpaque")),
            timestamp=obj.get("timestamp"),
            raw=obj,
        )


def last_assistant_message(
    events_path: Path,
    *,
    require_content: bool = True,
) -> Optional[AssistantMessage]:
    """Return the most recent assistant message.

    By default the search is restricted to messages with non-empty
    ``content`` - a tool-only assistant turn isn't really a "response" the
    user can edit. Set ``require_content=False`` to also consider tool-only
    turns.
    """
    last: Optional[AssistantMessage] = None
    for msg in iter_assistant_messages(events_path):
        if require_content and not msg.content:
            continue
        last = msg
    return last


def _atomic_write(path: Path, lines: list[str]) -> None:
    """Atomically replace ``path`` with the given lines."""
    directory = path.parent
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".",
        suffix=".tmp",
        dir=str(directory),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _backup_path(path: Path, suffix: str) -> Path:
    """Pick a backup path that won't collide with an existing one.

    The first call writes ``events.jsonl.bak``; subsequent calls add a
    timestamp so previous backups are preserved.
    """
    candidate = path.with_suffix(path.suffix + suffix)
    if not candidate.exists():
        return candidate
    stamp = time.strftime("%Y%m%dT%H%M%S")
    base = path.with_suffix(f"{path.suffix}{suffix}.{stamp}")
    if not base.exists():
        return base
    # Extremely unlikely (sub-second collision); add a counter.
    n = 1
    while True:
        c = path.with_suffix(f"{path.suffix}{suffix}.{stamp}.{n}")
        if not c.exists():
            return c
        n += 1


def replace_assistant_content(
    events_path: Path,
    new_content: str,
    *,
    message_id: Optional[str] = None,
    keep_reasoning: bool = False,
    backup_suffix: str = DEFAULT_BACKUP_SUFFIX,
) -> EditResult:
    """Replace the ``content`` of an assistant message in-place.

    Parameters
    ----------
    events_path:
        Path to the session's ``events.jsonl``.
    new_content:
        The replacement text. May be empty.
    message_id:
        If supplied, edit the message with this ``messageId``. Otherwise the
        most recent assistant message with non-empty ``content`` is edited.
    keep_reasoning:
        If False (default) the encrypted ``reasoningOpaque`` blob and any
        ``reasoningText`` are stripped from the edited message. Most
        providers (Anthropic in particular) refuse to replay a thinking
        signature whose associated content has changed, so dropping it is
        almost always what you want.
    backup_suffix:
        Suffix used for the on-disk backup of the previous events file.

    Returns an :class:`EditResult` describing what changed.
    """
    lines = _read_lines(events_path)
    target_idx: Optional[int] = None
    target_obj: Optional[dict] = None

    if message_id:
        for idx, raw_line in enumerate(lines):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if obj.get("type") != ASSISTANT_EVENT:
                continue
            if str((obj.get("data") or {}).get("messageId", "")) == message_id:
                target_idx, target_obj = idx, obj
        if target_idx is None:
            raise LookupError(
                f"no assistant.message with messageId={message_id!r}"
            )
    else:
        for idx, raw_line in enumerate(lines):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if obj.get("type") != ASSISTANT_EVENT:
                continue
            data = obj.get("data") or {}
            if not (data.get("content") or ""):
                continue
            target_idx, target_obj = idx, obj
        if target_idx is None:
            raise LookupError(
                "no assistant.message with non-empty content found"
            )

    assert target_obj is not None and target_idx is not None
    data = target_obj.setdefault("data", {})
    previous = data.get("content") or ""
    data["content"] = new_content

    stripped_reasoning = False
    if not keep_reasoning:
        if "reasoningOpaque" in data or "reasoningText" in data:
            stripped_reasoning = True
        data.pop("reasoningOpaque", None)
        data.pop("reasoningText", None)

    lines[target_idx] = json.dumps(target_obj, ensure_ascii=False) + "\n"

    backup = _backup_path(events_path, backup_suffix)
    shutil.copy2(events_path, backup)
    _atomic_write(events_path, lines)

    return EditResult(
        events_path=events_path,
        backup_path=backup,
        message_id=str(data.get("messageId", "")),
        line_index=target_idx,
        previous_content=previous,
        new_content=new_content,
        stripped_reasoning=stripped_reasoning,
    )


def restore_backup(events_path: Path, backup_path: Optional[Path] = None) -> Path:
    """Restore ``events.jsonl`` from a backup file.

    If ``backup_path`` is omitted the default ``events.jsonl.bak`` next to
    the events file is used.
    """
    src = backup_path or events_path.with_suffix(events_path.suffix + DEFAULT_BACKUP_SUFFIX)
    if not src.is_file():
        raise FileNotFoundError(f"backup not found: {src}")
    shutil.copy2(src, events_path)
    return events_path
