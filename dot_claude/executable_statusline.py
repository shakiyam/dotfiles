#!/usr/bin/env python3
"""Claude Code status line: context usage, git changes, handoff, model, and rate limits.

It shows, separated by bars and leaving out any that do not apply: the context usage
as a bar, the counts of staged and other changed files in the project's repository,
a pending handoff in the project, the model and effort, and the rate limit windows
that Claude Code reports. Recording the usage and naming the handoff file belong to
the handoff hooks, so it passes its input to `context-handoff.py record`, which does
both, and changing the display leaves the handoff mechanism alone.

The branch and unpushed commits are left to herdr's sidebar, which already shows them.

It runs on the host interpreter with only the standard library because Claude Code
starts it after every assistant message and on the settings' refreshInterval.
"""

import json
import math
import os
import subprocess
import sys

CONTEXT_HANDOFF = os.path.join(os.path.expanduser("~"), ".claude", "hooks", "context-handoff.py")
SEPARATOR = " │ "
BAR_WIDTH = 10
# Yellow from context-handoff's THRESHOLD, when Claude starts proposing a handoff, and
# red where little room is left to write one before automatic compaction at 100%.
YELLOW_FROM = 50
RED_FROM = 80
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
RESET = "\033[0m"


def record(raw_event):
    """Record the usage and return the project's handoff path, or None on failure."""
    try:
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-I", CONTEXT_HANDOFF, "record"],
            input=raw_event,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    path = result.stdout.strip()
    return path if result.returncode == 0 and path else None


def context_segment(event):
    used = (event.get("context_window") or {}).get("used_percentage")
    if used is None:
        return "ctx --"
    # Rounding down keeps the shown number on the same side of each boundary as the
    # color and the handoff hook's comparison.
    percent = math.floor(used)
    filled = min(BAR_WIDTH, max(0, percent * BAR_WIDTH // 100))
    bar = "▓" * filled + "░" * (BAR_WIDTH - filled)
    color = RED if used >= RED_FROM else YELLOW if used >= YELLOW_FROM else GREEN
    return f"{color}ctx {bar} {percent}%{RESET}"


def git_segment(project_dir):
    try:
        result = subprocess.run(  # noqa: S603
            # Without --no-optional-locks, status may take index.lock to refresh the
            # index, and the refreshInterval runs would collide with the user's commits.
            ["git", "--no-optional-locks", "-C", project_dir, "status", "--porcelain"],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    staged = unstaged = 0
    for line in result.stdout.splitlines():
        index, worktree = line[0], line[1]
        if line.startswith("??"):
            unstaged += 1
            continue
        # A file staged and then changed again counts on both sides.
        if index != " ":
            staged += 1
        if worktree != " ":
            unstaged += 1
    counts = []
    if staged:
        counts.append(f"{staged} staged")
    if unstaged:
        counts.append(f"{unstaged} unstaged")
    return " · ".join(counts) or None


def model_segment(event):
    parts = [
        (event.get("model") or {}).get("display_name"),
        (event.get("effort") or {}).get("level"),
    ]
    return " · ".join(part for part in parts if part) or None


def rate_limit_segment(event):
    limits = event.get("rate_limits") or {}
    parts = [
        f"{label} used {math.floor(window['used_percentage'])}%"
        for label, window in (("5h", limits.get("five_hour")), ("7d", limits.get("seven_day")))
        if window and window.get("used_percentage") is not None
    ]
    return " · ".join(parts) or None


def main():
    raw_event = sys.stdin.read()
    try:
        event = json.loads(raw_event)
    except ValueError as error:
        print(f"statusline: {error!r}", file=sys.stderr)
        return 1
    handoff = record(raw_event)
    workspace = event.get("workspace") or {}
    project_dir = workspace.get("project_dir") or event.get("cwd") or os.getcwd()
    segments = [
        context_segment(event),
        git_segment(project_dir),
        "handoff pending" if handoff and os.path.exists(handoff) else None,
        model_segment(event),
        rate_limit_segment(event),
    ]
    print(SEPARATOR.join(segment for segment in segments if segment))
    return 0


if __name__ == "__main__":
    sys.exit(main())
