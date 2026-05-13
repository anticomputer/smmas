# smmas

**s**udo **m**ake **m**e **a** **s**andwich ([xkcd #149](https://xkcd.com/149/)) — edit the **last assistant response**
of an active GitHub Copilot CLI session, so the next turn sees your edited text
instead of the model's original output.

The Copilot CLI persists every conversational event — user messages, assistant
messages, tool calls, hooks — to an append-only `events.jsonl` inside the
session directory at:

```
~/.copilot/session-state/<session-id>/events.jsonl
```

`smmas` locates the session whose recorded `cwd` matches your current
directory and rewrites the last `assistant.message` event whose `content` field
is non-empty, preserving every other event byte-for-byte.

## Install

### Option A — `pipx` (recommended for everyday use)

`pipx` puts `smmas` in its own isolated venv and exposes the command on your
`$PATH`, so you can call it from any directory without activating anything.

```bash
brew install pipx
pipx ensurepath                # adds ~/.local/bin to PATH; open a new shell after

pipx install -e /Users/anticomputer/sudo-make-me-a-sandwich
which smmas                    # -> ~/.local/bin/smmas
smmas --version
```

The `-e` flag makes the install editable, so changes to `src/smmas/*.py` take
effect immediately with no reinstall. Useful follow-ups:

```bash
pipx list                      # show installed tools and their venvs
pipx reinstall smmas           # rebuild the venv (e.g. after a Python upgrade)
pipx uninstall smmas           # remove the venv + the ~/.local/bin/smmas symlink
```

Caveat: because the install is editable, **don't move or rename the project
directory** without running `pipx reinstall smmas` afterward.

### Option B — local venv (good for development)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
# or, with tests:
pip install -e ".[test]"
```

The `smmas` command is then available whenever the venv is activated. To call
it from anywhere without activating, symlink the entry point onto your `$PATH`:

```bash
mkdir -p ~/.local/bin
ln -s "$PWD/.venv/bin/smmas" ~/.local/bin/smmas
```

## Quick usage

> ⚠️ **After every edit, run `/resume` inside your active Copilot CLI session
> to reload the modified `events.jsonl`.** The running CLI keeps the
> conversation in memory, so on-disk changes only take effect on the next
> resume. The next user message you send after `/resume` will see your edited
> assistant response as context.

A typical flow looks like:

```bash
# 1. in a separate terminal, edit the last assistant response
smmas set --text "GOODBYE WORLD"

# 2. in the Copilot CLI session, reload the on-disk history
/resume

# 3. send your next message — the model now sees "GOODBYE WORLD"
#    as the last assistant turn
```

Other commands:

```bash
# show the last assistant response in this session
smmas show

# pipe the new content from anywhere
echo "edited" | smmas replace --file -

# open it in $EDITOR for interactive editing
smmas edit

# undo the last edit (then /resume again to reload the restored version)
smmas restore

# list recent assistant turns with previews
smmas list --with-content --limit 5

# discover sessions
smmas sessions
```

The CLI auto-detects the active session by:

1. Finding session directories whose `workspace.yaml` records the current `cwd`.
2. Filtering to those with a live `inuse.<pid>.lock` file.
3. Picking the most recently updated match.

Pass `--session-id <id>` for an explicit choice, `--cwd <path>` to match a
different directory, or `--any-session` to skip the lock check (handy for
sessions you've just exited).

## Behaviour

- **Backups**: every edit copies `events.jsonl` to `events.jsonl.bak` first.
  Subsequent edits create timestamped backups so nothing is ever lost.
- **Reasoning blobs**: by default the encrypted `reasoningOpaque` and
  `reasoningText` fields are stripped from the edited message. Most providers
  (Anthropic in particular) reject extended-thinking signatures whose
  associated content has been mutated. Pass `--keep-reasoning` if you need
  the original blob retained.
- **Live sessions**: if the target session is currently in use, the running
  CLI keeps an in-memory copy of `events.jsonl`, so your edit on disk has no
  effect until the session reloads its history. **Run `/resume` inside the
  Copilot CLI session after every `smmas` edit** to pick up the changes; the
  next user message you send will then see the edited assistant response as
  context. The tool prints a warning whenever it edits a locked session as a
  reminder.
- **Atomicity**: the new file is written to a temp file and renamed over the
  old one via `os.replace`, so a crash mid-write cannot leave a half-written
  events log.

## Library

```python
from smmas import find_active_session, replace_assistant_content

session = find_active_session()
if session is None:
    raise SystemExit("no active session")

result = replace_assistant_content(
    session.events_file,
    "GOODBYE WORLD",
    keep_reasoning=False,  # default
)
print("backup at", result.backup_path)
```

## Tests

```bash
pytest
```
