#!/usr/bin/env python3
"""PreToolUse hook that denies a session's edit to a file in another repository.

Work in a repository belongs to that repository's own session, where the user can
watch the diff in Hunk; the instructions alone did not stop sessions from editing
sibling repositories directly. For Edit, Write, and NotebookEdit, this hook finds
the git top level of the target file and of the directory the session started in
(CLAUDE_PROJECT_DIR, or the event's cwd without it). When the target is inside a
repository other than the session's own, it returns a "deny" decision whose reason
tells Claude how to proceed instead. It does not "ask" because Claude Code shows an
ask reason only to the user, so a Claude whose edit the user refused could only
stop rather than switch to the right workflow.

A file outside any repository may be a dotfile that chezmoi deploys from a source
in a repository; editing it and running `chezmoi add` changes that repository just
the same, so the hook asks `chezmoi source-path` for the source and judges that
instead. Other files outside any repository, such as memories and scratchpads, and
new files that chezmoi does not manage yet, pass without a decision.

It is a reminder of the workflow, not a security boundary, so it fails open: on an
unreadable input it exits 1, a non-blocking hook error, a missing or failing chezmoi
counts as an unmanaged file, and the settings leave onFailure unset so that a crash
or timeout does not block the edit either.

It runs on the host interpreter rather than in a container because Claude Code
starts it before every edit, and it uses only the standard library so that it
works on any host with python3.
"""

import json
import os
import subprocess
import sys


def repository_top(path):
    """Return the nearest ancestor of path that holds a .git entry, or None."""
    directory = path
    # A file that Write is about to create may sit under directories that do not
    # exist yet, so the search starts from the nearest existing ancestor.
    while not os.path.isdir(directory):
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent
    while True:
        # .git is a file in worktrees and submodules, so any entry marks the top.
        if os.path.lexists(os.path.join(directory, ".git")):
            return directory
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent


def chezmoi_source(path):
    """Return the chezmoi source of a deployed path, or None if chezmoi does not manage it."""
    try:
        # The argument list runs no shell, and chezmoi is found on PATH as it is when
        # the user runs it.
        result = subprocess.run(  # noqa: S603
            ["chezmoi", "source-path", path],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    source = result.stdout.strip()
    return os.path.realpath(source) if result.returncode == 0 and source else None


def main():
    try:
        event = json.load(sys.stdin)
        cwd = event.get("cwd") or os.getcwd()
        tool_input = event["tool_input"]
        target = tool_input.get("file_path") or tool_input["notebook_path"]
        target = os.path.realpath(os.path.join(cwd, target))
        project = os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or cwd)
    except Exception as error:  # Fail open: this is a reminder, not a guard.
        print(f"cross-repo-edit-check: cannot check the edit: {error!r}", file=sys.stderr)
        return 1
    target_top = repository_top(target)
    location = f"{target} is in the repository {target_top}"
    if target_top is None:
        source = chezmoi_source(target)
        target_top = source and repository_top(source)
        location = (
            f"{target} is deployed by chezmoi from {source},"
            f" which is in the repository {target_top}"
        )
    project_top = repository_top(project)
    if target_top is None or target_top == project_top:
        return 0
    session_repo = f"the repository {project_top}" if project_top else "no repository"
    reason = (
        f"cross-repo-edit-check: {location},"
        f" but this session belongs to {session_repo}. Do not edit it directly or work"
        " around this check with Bash; hand the change to that repository's own"
        " session with orchestrate-repos."
    )
    decision = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    print(json.dumps(decision))
    return 0


if __name__ == "__main__":
    sys.exit(main())
