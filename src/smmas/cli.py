"""Command-line entry point for ``smmas``."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Optional

from .editor import (
    EditResult,
    iter_assistant_messages,
    last_assistant_message,
    replace_assistant_content,
    restore_backup,
)
from .session import (
    SessionInfo,
    find_active_session,
    iter_sessions,
)


# ---------------------------------------------------------------------------
# Session resolution
# ---------------------------------------------------------------------------


def _resolve_session(args: argparse.Namespace) -> SessionInfo:
    state_root = Path(args.state_root).expanduser() if args.state_root else None
    if args.session_id:
        for sess in iter_sessions(state_root):
            if sess.session_id == args.session_id or sess.path.name == args.session_id:
                return sess
        sys.exit(f"error: no session matching id {args.session_id!r}")

    sess = find_active_session(
        cwd=Path(args.cwd).expanduser() if args.cwd else None,
        state_root=state_root,
        require_lock=not args.any_session,
    )
    if sess is None:
        hint = (
            "no active session matched the current directory "
            f"({args.cwd or os.getcwd()!r}); pass --session-id, --cwd, "
            "or --any-session to relax the lock requirement"
        )
        sys.exit(f"error: {hint}")
    return sess


def _add_session_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--session-id",
        help="Operate on this exact session id (or directory name) instead of auto-detecting.",
    )
    p.add_argument(
        "--cwd",
        help="Match sessions whose recorded cwd equals this path (default: $PWD).",
    )
    p.add_argument(
        "--state-root",
        help="Override ~/.copilot/session-state (also via $COPILOT_STATE_ROOT).",
    )
    p.add_argument(
        "--any-session",
        action="store_true",
        help="Don't require a live inuse.<pid>.lock file (matches recently-closed sessions too).",
    )


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------


def _print_session_banner(sess: SessionInfo, *, stream=sys.stderr) -> None:
    locked = "locked" if sess.is_locked else "unlocked"
    print(
        f"# session={sess.session_id} ({locked})\n"
        f"# path={sess.path}\n"
        f"# cwd={sess.cwd}",
        file=stream,
    )


def cmd_sessions(args: argparse.Namespace) -> int:
    state_root = Path(args.state_root).expanduser() if args.state_root else None
    rows = list(iter_sessions(state_root))
    if args.cwd:
        target = os.path.realpath(os.path.expanduser(args.cwd))
        rows = [s for s in rows if s.cwd and os.path.realpath(s.cwd) == target]
    rows.sort(
        key=lambda s: s.updated_at or datetime.min,
        reverse=True,
    )
    for sess in rows[: args.limit]:
        marker = "*" if sess.is_locked else " "
        ts = sess.updated_at.isoformat() if sess.updated_at else "?"
        print(f"{marker} {sess.session_id}  {ts}  {sess.cwd}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    sess = _resolve_session(args)
    if not args.quiet:
        _print_session_banner(sess)
    msg = last_assistant_message(sess.events_file, require_content=not args.allow_empty)
    if msg is None:
        sys.exit("error: no assistant message with content found in this session")
    if args.json:
        import json as _json
        print(_json.dumps(msg.raw, ensure_ascii=False, indent=2))
    else:
        print(msg.content, end="" if msg.content.endswith("\n") else "\n")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    sess = _resolve_session(args)
    if not args.quiet:
        _print_session_banner(sess)
    msgs = list(iter_assistant_messages(sess.events_file))
    if args.with_content:
        msgs = [m for m in msgs if m.content]
    if args.limit:
        msgs = msgs[-args.limit :]
    for m in msgs:
        preview = (m.content or "").splitlines()[0] if m.content else "<no text>"
        if len(preview) > 80:
            preview = preview[:77] + "..."
        flags = []
        if m.has_tool_requests:
            flags.append("tools")
        if m.has_reasoning:
            flags.append("think")
        flag_str = ",".join(flags) if flags else "-"
        print(
            f"line={m.line_index:<5} turn={m.turn_id or '?':<4} "
            f"id={m.message_id} flags={flag_str:<10} {preview}"
        )
    return 0


def _read_replacement(args: argparse.Namespace) -> str:
    if args.text is not None:
        return args.text
    if args.file:
        if args.file == "-":
            return sys.stdin.read()
        return Path(args.file).expanduser().read_text(encoding="utf-8")
    if not sys.stdin.isatty():
        return sys.stdin.read()
    sys.exit("error: provide replacement text via --text, --file, or stdin")


def _apply_edit(args: argparse.Namespace, new_content: str) -> EditResult:
    sess = _resolve_session(args)
    if not args.quiet:
        _print_session_banner(sess)
        if sess.is_locked:
            print(
                "# WARNING: this session is currently in use; the running CLI "
                "may have an in-memory copy of events.jsonl. The edit takes "
                "effect for sure on the next /resume of this session.",
                file=sys.stderr,
            )
    return replace_assistant_content(
        sess.events_file,
        new_content,
        message_id=args.message_id,
        keep_reasoning=args.keep_reasoning,
    )


def cmd_set(args: argparse.Namespace) -> int:
    new_content = _read_replacement(args)
    result = _apply_edit(args, new_content)
    _print_edit_result(result, quiet=args.quiet)
    return 0


def cmd_replace(args: argparse.Namespace) -> int:
    return cmd_set(args)


def cmd_edit(args: argparse.Namespace) -> int:
    sess = _resolve_session(args)
    if not args.quiet:
        _print_session_banner(sess)
    msg = last_assistant_message(sess.events_file, require_content=not args.allow_empty)
    if msg is None:
        sys.exit("error: no assistant message with content found in this session")

    editor_cmd = (
        args.editor
        or os.environ.get("VISUAL")
        or os.environ.get("EDITOR")
        or _default_editor()
    )
    if not editor_cmd:
        sys.exit("error: no editor found; set $EDITOR or pass --editor")

    with tempfile.NamedTemporaryFile(
        "w", suffix=".md", prefix="copilot-edit-", delete=False, encoding="utf-8"
    ) as fh:
        tmp_path = Path(fh.name)
        fh.write(msg.content)
    try:
        rc = subprocess.call([*editor_cmd.split(), str(tmp_path)])
        if rc != 0:
            sys.exit(f"error: editor exited with status {rc}; aborting")
        new_content = tmp_path.read_text(encoding="utf-8")
        if new_content == msg.content:
            print("# no changes; events.jsonl untouched", file=sys.stderr)
            return 0
        # Strip the trailing newline editors tend to add only if the original
        # didn't have one - this keeps idempotent edits clean.
        if new_content.endswith("\n") and not msg.content.endswith("\n"):
            new_content = new_content[:-1]
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass

    if not args.quiet and sess.is_locked:
        print(
            "# WARNING: this session is currently in use; the running CLI "
            "may have an in-memory copy of events.jsonl. The edit takes "
            "effect for sure on the next /resume of this session.",
            file=sys.stderr,
        )
    result = replace_assistant_content(
        sess.events_file,
        new_content,
        message_id=msg.message_id,
        keep_reasoning=args.keep_reasoning,
    )
    _print_edit_result(result, quiet=args.quiet)
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    sess = _resolve_session(args)
    if not args.quiet:
        _print_session_banner(sess)
    backup = Path(args.backup).expanduser() if args.backup else None
    restored = restore_backup(sess.events_file, backup)
    src = backup or restored.with_suffix(restored.suffix + ".bak")
    print(f"restored {restored} from {src}")
    return 0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _default_editor() -> Optional[str]:
    for candidate in ("nano", "vi", "vim"):
        if shutil.which(candidate):
            return candidate
    return None


def _print_edit_result(result: EditResult, *, quiet: bool) -> None:
    if quiet:
        return
    print(
        f"edited messageId={result.message_id} (line {result.line_index})",
        file=sys.stderr,
    )
    print(f"backup: {result.backup_path}", file=sys.stderr)
    if result.stripped_reasoning:
        print(
            "stripped reasoningOpaque/reasoningText (use --keep-reasoning to retain)",
            file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="smmas",
        description=(
            "smmas (sudo make me a sandwich): edit the last assistant response "
            "of an active GitHub Copilot CLI session so the next turn sees "
            "your edited text instead of the model's original output."
        ),
    )
    parser.add_argument("--version", action="version", version=_pkg_version())
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("sessions", help="List Copilot CLI sessions on this machine.")
    p.add_argument("--cwd", help="Only show sessions whose cwd matches this path.")
    p.add_argument("--state-root", help="Override ~/.copilot/session-state.")
    p.add_argument("--limit", type=int, default=20, help="Max rows to print (default 20).")
    p.set_defaults(func=cmd_sessions)

    p = sub.add_parser("show", help="Print the last assistant message text.")
    _add_session_args(p)
    p.add_argument("--json", action="store_true", help="Emit the full event as JSON.")
    p.add_argument("--allow-empty", action="store_true", help="Include tool-only turns.")
    p.add_argument("-q", "--quiet", action="store_true", help="Suppress banner.")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("list", help="List recent assistant messages.")
    _add_session_args(p)
    p.add_argument("--limit", type=int, default=10, help="Show only the last N (default 10).")
    p.add_argument(
        "--with-content",
        action="store_true",
        help="Skip tool-only turns (no text content).",
    )
    p.add_argument("-q", "--quiet", action="store_true", help="Suppress banner.")
    p.set_defaults(func=cmd_list)

    common_edit_args = argparse.ArgumentParser(add_help=False)
    common_edit_args.add_argument(
        "--message-id",
        help="Edit the assistant.message with this exact id (default: last with content).",
    )
    common_edit_args.add_argument(
        "--keep-reasoning",
        action="store_true",
        help="Retain reasoningOpaque/reasoningText (default: strip on edit).",
    )
    common_edit_args.add_argument("-q", "--quiet", action="store_true")

    p = sub.add_parser(
        "set",
        parents=[common_edit_args],
        help="Replace the last assistant response with --text, --file, or stdin.",
    )
    _add_session_args(p)
    p.add_argument("--text", help="Replacement text passed inline.")
    p.add_argument(
        "--file",
        help="Read replacement text from this path (use '-' for stdin).",
    )
    p.set_defaults(func=cmd_set)

    p = sub.add_parser(
        "replace",
        parents=[common_edit_args],
        help="Alias for `set` (often reads better when piping a file/stdin).",
    )
    _add_session_args(p)
    p.add_argument("--text", help="Replacement text passed inline.")
    p.add_argument("--file", help="Read replacement text from this path (use '-' for stdin).")
    p.set_defaults(func=cmd_replace)

    p = sub.add_parser(
        "edit",
        parents=[common_edit_args],
        help="Open the last assistant response in $EDITOR for in-place editing.",
    )
    _add_session_args(p)
    p.add_argument("--editor", help="Editor command (default: $VISUAL, $EDITOR, then nano/vi).")
    p.add_argument("--allow-empty", action="store_true", help="Edit tool-only turns too.")
    p.set_defaults(func=cmd_edit)

    p = sub.add_parser("restore", help="Restore events.jsonl from its .bak backup.")
    _add_session_args(p)
    p.add_argument("--backup", help="Specific backup file to restore (default: events.jsonl.bak).")
    p.add_argument("-q", "--quiet", action="store_true")
    p.set_defaults(func=cmd_restore)

    return parser


def _pkg_version() -> str:
    try:
        from importlib.metadata import version
        return version("smmas")
    except Exception:
        return "0.1.0"


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
