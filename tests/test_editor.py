"""Tests for the events.jsonl mutation logic."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from smmas import (
    iter_assistant_messages,
    last_assistant_message,
    replace_assistant_content,
    restore_backup,
)
from smmas.session import (
    find_active_session,
    iter_sessions,
    read_workspace_meta,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _evt(**data) -> str:
    """Build a one-line JSON event with the given fields."""
    return json.dumps(data, ensure_ascii=False) + "\n"


def _assistant(content: str, *, message_id: str, turn: str, reasoning: bool = False,
               tools: bool = False) -> str:
    data = {
        "messageId": message_id,
        "turnId": turn,
        "interactionId": "abc",
        "content": content,
        "model": "claude-test",
    }
    if tools:
        data["toolRequests"] = [{"toolCallId": f"tc-{message_id}", "name": "bash"}]
    if reasoning:
        data["reasoningOpaque"] = "OPAQUE-BLOB"
        data["reasoningText"] = "thinking..."
    return _evt(
        type="assistant.message",
        data=data,
        id=f"evt-{message_id}",
        timestamp="2026-05-13T22:00:00.000Z",
    )


def _user(text: str) -> str:
    return _evt(
        type="user.message",
        data={"content": text, "interactionId": "abc"},
        id="user-1",
        timestamp="2026-05-13T22:00:00.000Z",
    )


@pytest.fixture
def events_file(tmp_path: Path) -> Path:
    p = tmp_path / "events.jsonl"
    p.write_text(
        "".join(
            [
                _user("hi"),
                _assistant("first reply", message_id="m1", turn="0", reasoning=True),
                _user("again"),
                _assistant("", message_id="m2", turn="1", tools=True),
                _assistant("HELLO WORLD", message_id="m3", turn="1", reasoning=True),
            ]
        ),
        encoding="utf-8",
    )
    return p


# ---------------------------------------------------------------------------
# Read API
# ---------------------------------------------------------------------------


def test_iter_assistant_messages_returns_all(events_file: Path):
    msgs = list(iter_assistant_messages(events_file))
    assert [m.message_id for m in msgs] == ["m1", "m2", "m3"]
    assert msgs[1].has_tool_requests is True
    assert msgs[1].content == ""


def test_last_assistant_message_skips_empty(events_file: Path):
    msg = last_assistant_message(events_file)
    assert msg is not None
    assert msg.message_id == "m3"
    assert msg.content == "HELLO WORLD"


def test_last_assistant_message_includes_empty_when_allowed(events_file: Path):
    msg = last_assistant_message(events_file, require_content=False)
    assert msg is not None and msg.message_id == "m3"


# ---------------------------------------------------------------------------
# Mutation
# ---------------------------------------------------------------------------


def test_replace_last_strips_reasoning_by_default(events_file: Path):
    result = replace_assistant_content(events_file, "GOODBYE WORLD")
    assert result.message_id == "m3"
    assert result.previous_content == "HELLO WORLD"
    assert result.stripped_reasoning is True
    assert result.backup_path.exists()

    lines = events_file.read_text(encoding="utf-8").splitlines()
    edited = json.loads(lines[result.line_index])
    assert edited["data"]["content"] == "GOODBYE WORLD"
    assert "reasoningOpaque" not in edited["data"]
    assert "reasoningText" not in edited["data"]

    others = [json.loads(l) for l in lines if l]
    m1 = next(o for o in others if o.get("type") == "assistant.message"
              and o["data"]["messageId"] == "m1")
    assert m1["data"]["reasoningOpaque"] == "OPAQUE-BLOB"


def test_replace_keep_reasoning(events_file: Path):
    result = replace_assistant_content(
        events_file, "kept", keep_reasoning=True
    )
    assert result.stripped_reasoning is False
    edited = json.loads(events_file.read_text().splitlines()[result.line_index])
    assert edited["data"]["reasoningOpaque"] == "OPAQUE-BLOB"


def test_replace_by_message_id(events_file: Path):
    result = replace_assistant_content(events_file, "edited m1", message_id="m1")
    assert result.message_id == "m1"
    edited = json.loads(events_file.read_text().splitlines()[result.line_index])
    assert edited["data"]["content"] == "edited m1"


def test_replace_unknown_id(events_file: Path):
    with pytest.raises(LookupError):
        replace_assistant_content(events_file, "x", message_id="nope")


def test_restore_backup_round_trip(events_file: Path):
    original = events_file.read_text(encoding="utf-8")
    replace_assistant_content(events_file, "GOODBYE WORLD")
    assert events_file.read_text(encoding="utf-8") != original
    restore_backup(events_file)
    assert events_file.read_text(encoding="utf-8") == original


def test_replace_handles_no_content_messages(tmp_path: Path):
    p = tmp_path / "events.jsonl"
    p.write_text(_assistant("", message_id="only", turn="0", tools=True), encoding="utf-8")
    with pytest.raises(LookupError):
        replace_assistant_content(p, "nope")


def test_second_edit_creates_distinct_backup(events_file: Path):
    first = replace_assistant_content(events_file, "a")
    second = replace_assistant_content(events_file, "b")
    assert first.backup_path != second.backup_path
    assert first.backup_path.exists() and second.backup_path.exists()


# ---------------------------------------------------------------------------
# Session discovery
# ---------------------------------------------------------------------------


def _make_session(root: Path, sid: str, cwd: str, *, locked_pid: int | None = None,
                  updated: str = "2026-05-13T22:00:00.000Z") -> Path:
    d = root / sid
    d.mkdir(parents=True)
    (d / "workspace.yaml").write_text(
        "\n".join(
            [
                f"id: {sid}",
                f"cwd: {cwd}",
                "user_named: false",
                f"updated_at: {updated}",
                "name: test",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (d / "events.jsonl").write_text("", encoding="utf-8")
    if locked_pid is not None:
        (d / f"inuse.{locked_pid}.lock").write_text("x", encoding="utf-8")
    return d


def test_read_workspace_meta(tmp_path: Path):
    sd = _make_session(tmp_path, "sid", "/proj/x")
    meta = read_workspace_meta(sd / "workspace.yaml")
    assert meta["id"] == "sid"
    assert meta["cwd"] == "/proj/x"
    assert meta["updated_at"].startswith("2026-")


def test_iter_sessions(tmp_path: Path):
    _make_session(tmp_path, "a", "/x")
    _make_session(tmp_path, "b", "/y")
    sessions = sorted(iter_sessions(tmp_path), key=lambda s: s.session_id)
    assert [s.session_id for s in sessions] == ["a", "b"]


def test_find_active_session_prefers_locked_match(tmp_path: Path):
    import os
    pid = os.getpid()
    target_cwd = str(tmp_path / "proj")
    (tmp_path / "proj").mkdir()
    _make_session(tmp_path, "older", target_cwd, locked_pid=pid,
                  updated="2026-01-01T00:00:00.000Z")
    _make_session(tmp_path, "newer-no-lock", target_cwd,
                  updated="2026-12-31T00:00:00.000Z")
    sess = find_active_session(cwd=Path(target_cwd), state_root=tmp_path)
    assert sess is not None and sess.session_id == "older"


def test_find_active_session_any_session_falls_back(tmp_path: Path):
    target_cwd = str(tmp_path / "proj")
    (tmp_path / "proj").mkdir()
    _make_session(tmp_path, "newest", target_cwd,
                  updated="2026-12-31T00:00:00.000Z")
    sess = find_active_session(
        cwd=Path(target_cwd), state_root=tmp_path, require_lock=False
    )
    assert sess is not None and sess.session_id == "newest"
