#!/usr/bin/env python3
"""Collect what the user did in past Claude Code sessions. Read-only.

Usage: collect.py summary|messages [--since TIME] [--until TIME]

TIME is an ISO 8601 date or date and time, in local time unless it has an offset. The
period includes --since (default: 14 days ago) and excludes --until (default: now).

- summary: prints counts as "<name>: <count>" lines. "! commands" and "slash commands"
  are followed by their most frequent entries, indented; ! commands are grouped by
  their first two words. "sessions" counts those with a prompt, a ! command, or a
  slash command. Suggestions and approval-only replies are also in "prompts".
- messages: prints what the user wrote, oldest first, as
  "<UTC time> <project> [<how it was sent>] <text>", with further lines of the text
  indented. "suggestion_accepted" is a text that Claude Code suggested and the user
  sent as is. Slash commands appear only with arguments, and ! commands do not appear.

Warnings go to stderr. The logs are ~/.claude/projects/*/*.jsonl; those of subagents,
one level further down, hold no input from the user. The format is internal to Claude
Code, so a count that drops to zero may mean that the format changed.
"""

import argparse
import collections
import datetime
import html
import json
import pathlib
import re
import sys

DEFAULT_PERIOD_DAYS = 14
# What Claude Code uses when cleanupPeriodDays is not set.
DEFAULT_RETENTION_DAYS = 30
TOP_COMMANDS = 15

# Matched only at the start of a tool error, because output that quotes these messages,
# such as a search through the logs, is not a denial.
DENIALS = {
    "denied by the user": re.compile(r"The user doesn't want to proceed"),
    "denied by the auto mode classifier": re.compile(
        r"Permission for this action was denied by the Claude Code auto mode classifier"
    ),
    "denied by a hook": re.compile(r"PreToolUse:\S+ hook error"),
}

# A reply that only lets Claude go on: a yes, a choice, a request to proceed, or these
# in a row. Matched after removing punctuation and spaces.
APPROVAL = re.compile(
    r"(?=.)"
    r"(はい|ok|yes)?"
    r"([a-z0-9]|(案?[a-z0-9]|(その|この)(計画|案|形|内容)|(すべて|全て)?推奨(通り|どおり))で)?"
    r"((進|すす)めて|続けて|お願い(します)?)?"
    r"(ください)?",
    re.IGNORECASE,
)

Message = collections.namedtuple("Message", "time project how text")


def parse_time(text):
    # Raises ValueError on an invalid time, which argparse reports. astimezone reads a
    # time without an offset as local.
    return datetime.datetime.fromisoformat(text).astimezone(datetime.UTC)


def format_time(time):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ")


def content_text(content):
    if isinstance(content, str):
        return content
    return "\n".join(block.get("text", "") for block in content or [])


def tag_text(name, text):
    match = re.search(rf"<{name}>(.*?)</{name}>", text, re.DOTALL)
    return html.unescape(match[1]).strip() if match else ""


def origin_kind(entry):
    return (entry.get("origin") or {}).get("kind")


def is_approval(text):
    return APPROVAL.fullmatch(re.sub(r"[\s。、.,!！]", "", text)) is not None


class Collector:
    def __init__(self, since, until):
        self.since = since
        self.until = until
        self.seen = set()
        self.sessions = set()
        self.messages = []
        self.counts = collections.Counter()
        self.shell_commands = collections.Counter()
        self.slash_commands = collections.Counter()
        self.unreadable = 0

    def read_log(self, path):
        project = None
        with path.open(encoding="utf-8", errors="replace") as file:
            for line in file:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    self.unreadable += 1
                    continue
                # Later rows follow the session's cd, so the first one names the project.
                project = project or pathlib.Path(row.get("cwd") or "").name
                if "timestamp" not in row:
                    continue
                time = parse_time(row["timestamp"])
                if self.since <= time < self.until:
                    self.read_row(row, time, project or path.parent.name, path.stem)

    def read_row(self, row, time, project, session):
        # A forked session starts with copies of rows from the original, with the same
        # uuid. It is a session of its own, but the copies must not count twice.
        is_copy = row.get("uuid") in self.seen
        if "uuid" in row:
            self.seen.add(row["uuid"])

        def add_input(counter, key):
            self.sessions.add(session)
            if not is_copy:
                counter[key] += 1

        def add_message(how, text):
            if not is_copy:
                self.messages.append(Message(time, project, how, text))

        def add_prompt(how, text):
            add_input(self.counts, "prompts")
            add_message(how, text)

        row_type = row.get("type")
        if row_type == "attachment":
            # A prompt sent while Claude works is recorded only as an attachment.
            attachment = row.get("attachment") or {}
            if attachment.get("type") == "queued_command" and origin_kind(attachment) == "human":
                add_prompt("while_working", content_text(attachment.get("prompt")))
        elif row_type == "system" and row.get("subtype") == "compact_boundary":
            if not is_copy:
                trigger = (row.get("compactMetadata") or {}).get("trigger")
                self.counts["manual" if trigger == "manual" else "automatic"] += 1
        elif row_type == "user" and not row.get("isMeta") and not row.get("isCompactSummary"):
            content = (row.get("message") or {}).get("content")
            text = content_text(content)
            if text.startswith("<bash-input>"):
                command = tag_text("bash-input", text)
                add_input(self.shell_commands, " ".join(command.split()[:2]))
                if row.get("acceptedSuggestion") and not is_copy:
                    self.counts["suggested commands"] += 1
            elif text.startswith(("<command-name>", "<command-message>")):
                name = tag_text("command-name", text)
                arguments = tag_text("command-args", text)
                add_input(self.slash_commands, name)
                if arguments:
                    add_message("command", f"{name} {arguments}")
            elif origin_kind(row) == "human":
                add_prompt(row.get("promptSource") or "unknown", text)
            elif isinstance(content, list) and not is_copy:
                self.read_denials(content)

    def read_denials(self, blocks):
        for block in blocks:
            if block.get("type") == "tool_result" and block.get("is_error"):
                text = content_text(block.get("content"))
                for name, pattern in DENIALS.items():
                    if pattern.match(text):
                        self.counts[name] += 1


def retention_days(claude_dir):
    try:
        settings = json.loads((claude_dir / "settings.json").read_text())
    except FileNotFoundError:
        settings = {}
    return settings.get("cleanupPeriodDays", DEFAULT_RETENTION_DAYS)


def print_top(name, commands):
    print(f"{name}: {commands.total()}")
    for command, count in commands.most_common(TOP_COMMANDS):
        print(f"  {count} {command}")


def print_summary(collector):
    counts = collector.counts
    messages = collector.messages
    suggested = sum(message.how == "suggestion_accepted" for message in messages)
    approvals = sum(is_approval(message.text) for message in messages)
    print(f"period: {format_time(collector.since)} to {format_time(collector.until)}")
    print(f"sessions: {len(collector.sessions)}")
    print(f"prompts: {counts['prompts']}")
    print(f"suggested prompts sent as is: {suggested}")
    print(f"suggested ! commands sent as is: {counts['suggested commands']}")
    print(f"approval-only replies: {approvals}")
    print(f"automatic compactions: {counts['automatic']}")
    print(f"manual compactions: {counts['manual']}")
    for name in DENIALS:
        print(f"{name}: {counts[name]}")
    print_top("! commands", collector.shell_commands)
    print_top("slash commands", collector.slash_commands)


def print_messages(collector):
    for message in sorted(collector.messages, key=lambda message: message.time):
        text = "\n  ".join(message.text.strip().splitlines())
        print(f"{format_time(message.time)} {message.project} [{message.how}] {text}")


def main():
    now = datetime.datetime.now(datetime.UTC)
    parser = argparse.ArgumentParser(description="Collect the user's input in past sessions.")
    parser.add_argument("command", choices=("summary", "messages"))
    parser.add_argument(
        "--since", type=parse_time, default=now - datetime.timedelta(days=DEFAULT_PERIOD_DAYS)
    )
    parser.add_argument("--until", type=parse_time, default=now)
    args = parser.parse_args()

    claude_dir = pathlib.Path.home() / ".claude"
    collector = Collector(args.since, args.until)
    for path in sorted((claude_dir / "projects").glob("*/*.jsonl")):
        collector.read_log(path)

    retention = retention_days(claude_dir)
    if args.since < now - datetime.timedelta(days=retention):
        print(
            f"collect: logs unused for {retention} days may have been deleted, so the start"
            " of the period may be incomplete",
            file=sys.stderr,
        )
    if collector.unreadable:
        print(f"collect: skipped {collector.unreadable} unreadable line(s)", file=sys.stderr)
    if args.command == "summary":
        print_summary(collector)
    else:
        print_messages(collector)


if __name__ == "__main__":
    main()
