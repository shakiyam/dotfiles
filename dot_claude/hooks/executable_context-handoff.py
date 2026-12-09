#!/usr/bin/env python3
"""Hooks that let a long session hand its work over to a fresh one.

Automatic compaction loses detail, while writing a handoff file at a stopping point
and running /clear has carried work over intact. Hook input has no context usage,
so the usage travels from the status line to the UserPromptSubmit hook in a file:

- record (called by the status line script with its input): records used_percentage,
  which is relative to the window that triggers automatic compaction, in a file per
  session, and prints the project's handoff path for the status line to check.
- prompt (UserPromptSubmit): when the recorded usage is at or over THRESHOLD, tells
  Claude to propose a handoff at the next stopping point.
- session (SessionStart): names the project's handoff path, which a new session
  could not find on its own, and on startup or /clear loads a pending handoff and
  moves it to the archive, so each handoff is read once and stays recoverable. It
  also removes usage records left by sessions that ended.

The handoff file is keyed by the project directory with the same naming as
~/.claude/projects/, so all sessions of one project share it.

It is a reminder, not a guard, so it fails open: on an unreadable input it exits 1, a
non-blocking hook error. It runs on the host interpreter with only the standard
library because Claude Code starts it on every prompt and status line update.
"""

import contextlib
import json
import os
import re
import sys
import tempfile
import time

THRESHOLD = 50
# Records untouched this long belong to sessions that ended; a live session rewrites
# its record whenever an assistant message arrives.
USAGE_MAX_AGE = 7 * 24 * 60 * 60
# Claude Code passes at most 10,000 characters of hook output and cuts the rest down
# to 2,000, so a longer handoff is handed over as a path to read.
HANDOFF_MAX_INLINE = 9000


def usage_dir():
    # The runtime directory is a tmpfs that a reboot clears, which suits per-session
    # records; the fallback keeps the hook working where it is unset.
    return os.path.join(
        os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir(), "claude-context"
    )


def usage_path(session_id):
    # The session ID becomes a file name, so it must not reach outside the directory.
    if not re.fullmatch(r"[0-9A-Za-z_-]+", session_id):
        raise ValueError(f"unexpected session_id {session_id!r}")
    return os.path.join(usage_dir(), session_id)


def handoffs_dir():
    return os.path.join(os.path.expanduser("~"), ".claude", "handoffs")


def project_key(event):
    # Status line input names the project in workspace.project_dir; hook input has
    # only cwd, which CLAUDE_PROJECT_DIR overrides because cwd follows the session's cd.
    project = (
        (event.get("workspace") or {}).get("project_dir")
        or os.environ.get("CLAUDE_PROJECT_DIR")
        or event["cwd"]
    )
    return re.sub(r"[^0-9A-Za-z]", "-", project)


def handoff_path(event):
    return os.path.join(handoffs_dir(), f"{project_key(event)}.md")


def print_context(event_name, context):
    output = {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": context}}
    print(json.dumps(output))


def record(event):
    used = (event.get("context_window") or {}).get("used_percentage")
    print(handoff_path(event))
    if used is None:
        # used_percentage is null early in a session; the last record stays valid.
        return
    path = usage_path(event["session_id"])
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    # Writing to a temporary file and renaming it keeps the prompt hook from reading
    # a half-written record.
    temporary = f"{path}.tmp"
    with open(temporary, "w") as file:
        file.write(str(used))
    os.replace(temporary, path)


def prompt(event):
    try:
        with open(usage_path(event["session_id"])) as file:
            used = float(file.read())
    except FileNotFoundError:
        return
    if used < THRESHOLD:
        return
    print_context(
        "UserPromptSubmit",
        f"context-handoff: the context is {used:.0f}% used, at or over {THRESHOLD}%."
        " At the next point where you stop for the user, propose writing a handoff to"
        f" {handoff_path(event)} and running /clear, as CLAUDE.md describes.",
    )


def archive_path(key):
    archive = os.path.join(handoffs_dir(), "archive")
    os.makedirs(archive, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S")
    path = os.path.join(archive, f"{key}-{stamp}.md")
    count = 1
    while os.path.exists(path):
        count += 1
        path = os.path.join(archive, f"{key}-{stamp}-{count}.md")
    return path


def remove_stale_usage():
    try:
        names = os.listdir(usage_dir())
    except FileNotFoundError:
        return
    cutoff = time.time() - USAGE_MAX_AGE
    for name in names:
        path = os.path.join(usage_dir(), name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
        except FileNotFoundError:
            pass


def session(event):
    remove_stale_usage()
    # After /compact, or /clear if it keeps the session ID, the record holds the usage
    # from before until the status line next updates.
    if event.get("source") in ("startup", "clear", "compact"):
        with contextlib.suppress(FileNotFoundError):
            os.remove(usage_path(event["session_id"]))
    path = handoff_path(event)
    lines = [f"context-handoff: this project's handoff file is {path}."]
    # resume, compact, and fork continue a conversation, so a pending handoff is left
    # for the next new conversation in the project.
    if event.get("source") in ("startup", "clear") and os.path.exists(path):
        with open(path) as file:
            handoff = file.read()
        archived = archive_path(project_key(event))
        os.replace(path, archived)
        if len(handoff) > HANDOFF_MAX_INLINE:
            lines.append(
                f"A handoff from an earlier session is too long to include; read {archived}"
                " before anything else and continue from it."
            )
        else:
            lines.append(
                f"A handoff from an earlier session follows, moved to {archived};"
                " continue from it.\n\n" + handoff
            )
    print_context("SessionStart", "\n".join(lines))


def main():
    commands = {"record": record, "prompt": prompt, "session": session}
    try:
        command = commands[sys.argv[1]]
        event = json.load(sys.stdin)
        command(event)
    except Exception as error:  # Fail open: this is a reminder, not a guard.
        print(f"context-handoff: {error!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
