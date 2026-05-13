"""smmas: edit the last assistant response of an active Copilot CLI session."""

from .session import (
    SessionInfo,
    default_state_root,
    find_active_session,
    iter_sessions,
    read_workspace_meta,
)
from .editor import (
    AssistantMessage,
    EditResult,
    iter_assistant_messages,
    last_assistant_message,
    replace_assistant_content,
    restore_backup,
)

__all__ = [
    "SessionInfo",
    "AssistantMessage",
    "EditResult",
    "default_state_root",
    "find_active_session",
    "iter_sessions",
    "read_workspace_meta",
    "iter_assistant_messages",
    "last_assistant_message",
    "replace_assistant_content",
    "restore_backup",
]

__version__ = "0.1.0"
