import datetime
import itertools
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

COLLECT = (
    pathlib.Path(__file__).resolve().parent.parent
    / "dot_claude"
    / "skills"
    / "review-sessions"
    / "executable_collect.py"
)

BEFORE_PERIOD = "2026-01-31T23:59:59.999Z"
PERIOD_START = "2026-02-01T00:00:00Z"
IN_PERIOD = "2026-02-01T10:20:30.400Z"
PERIOD_END = "2026-02-02T00:00:00Z"


def days_ago(days):
    moment = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=days)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class CollectTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = pathlib.Path(temporary.name)
        self.projects = self.home / ".claude" / "projects"
        self.projects.mkdir(parents=True)
        self.numbers = itertools.count()

    def row(self, row_type, timestamp=IN_PERIOD, **fields):
        return {
            "type": row_type,
            "uuid": f"uuid-{next(self.numbers)}",
            "timestamp": timestamp,
            "cwd": "/home/user/app",
            **fields,
        }

    def user(self, content, timestamp=IN_PERIOD, **fields):
        return self.row("user", timestamp, message={"role": "user", "content": content}, **fields)

    def typed(self, text, timestamp=IN_PERIOD, source="typed"):
        return self.user(text, timestamp, origin={"kind": "human"}, promptSource=source)

    def tool_error(self, text):
        return self.user([{"type": "tool_result", "is_error": True, "content": text}])

    def write_log(self, session_id, rows, directory="-home-user-app"):
        path = self.projects / directory / f"{session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({**row, "sessionId": session_id}) + "\n" for row in rows]
        path.write_text("".join(lines))
        return path

    def run_collect(self, *args):
        return subprocess.run(
            [sys.executable, "-I", str(COLLECT), *args],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "HOME": str(self.home), "TZ": "UTC"},
        )

    def collect(self, command):
        result = self.run_collect(command, "--since", PERIOD_START, "--until", PERIOD_END)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def test_summary_counts_sessions_and_prompts_from_the_user_only(self):
        self.write_log(
            "first-session",
            [
                self.typed("typed request"),
                self.typed("request sent from the queue", source="queued"),
                self.user("from another session", origin={"kind": "peer"}),
                self.user("task finished", origin={"kind": "task-notification"}),
                self.user("injected by the harness", isMeta=True),
                self.user("summary of the conversation", isCompactSummary=True),
            ],
        )
        self.write_log("second-session", [self.typed("another request")])
        self.write_log("unattended-session", [self.user("prompt", promptSource="sdk")])
        self.write_log("first-session/subagents/agent", [self.typed("subagent prompt")])
        summary = self.collect("summary")
        self.assertIn("sessions: 2", summary)
        self.assertIn("prompts: 3", summary)

    def test_prompts_sent_while_claude_works_are_included(self):
        # Claude Code records these as attachments instead of user rows.
        def queued(text, kind):
            attachment = {"type": "queued_command", "prompt": text, "origin": {"kind": kind}}
            return self.row("attachment", attachment=attachment)

        self.write_log(
            "session", [queued("also fix this", "human"), queued("peer request", "peer")]
        )
        self.assertIn("prompts: 1", self.collect("summary"))
        messages = "\n".join(self.collect("messages"))
        self.assertIn("also fix this", messages)
        self.assertNotIn("peer request", messages)

    def test_period_includes_its_start_and_excludes_its_end(self):
        self.write_log(
            "session",
            [
                self.typed("before", BEFORE_PERIOD),
                self.typed("at the start", PERIOD_START),
                self.typed("at the end", PERIOD_END),
            ],
        )
        self.assertIn("prompts: 1", self.collect("summary"))
        messages = self.collect("messages")
        self.assertEqual(len(messages), 1)
        self.assertIn("at the start", messages[0])

    def test_rows_copied_into_another_log_count_once(self):
        copied = self.typed("request before the fork")
        self.write_log("original", [copied])
        self.write_log("fork", [copied, self.typed("request after the fork")])
        summary = self.collect("summary")
        self.assertIn("sessions: 2", summary)
        self.assertIn("prompts: 2", summary)
        self.assertEqual(len(self.collect("messages")), 2)

    def test_summary_counts_accepted_suggestions_for_prompts_and_shell_commands(self):
        self.write_log(
            "session",
            [
                self.typed("suggested prompt", source="suggestion_accepted"),
                self.typed("typed prompt"),
                self.user("<bash-input>git push</bash-input>", acceptedSuggestion=True),
                self.user("<bash-stdout>done</bash-stdout>", acceptedSuggestion=True),
                self.user("<bash-input>git status</bash-input>"),
            ],
        )
        summary = self.collect("summary")
        self.assertIn("suggested prompts sent as is: 1", summary)
        self.assertIn("suggested ! commands sent as is: 1", summary)

    def test_summary_counts_replies_that_only_approve(self):
        approvals = ["はい", "はい。進めて。", "OK", "a", "Aで進めて", "その計画で進めてください"]
        approvals += ["すべて推奨通りで", "続けて"]
        others = ["はい、閉じて", "進めてよい理由は？", "状況は？", "。"]
        self.write_log("session", [self.typed(text) for text in approvals + others])
        self.assertIn(f"approval-only replies: {len(approvals)}", self.collect("summary"))

    def test_summary_separates_automatic_from_manual_compactions(self):
        def compaction(trigger):
            return self.row(
                "system", subtype="compact_boundary", compactMetadata={"trigger": trigger}
            )

        self.write_log("session", [compaction("auto"), compaction("auto"), compaction("manual")])
        summary = self.collect("summary")
        self.assertIn("automatic compactions: 2", summary)
        self.assertIn("manual compactions: 1", summary)

    def test_summary_separates_denials_by_who_denied(self):
        by_user = "The user doesn't want to proceed with this tool use."
        by_classifier = (
            "Permission for this action was denied by the Claude Code auto mode classifier."
        )
        by_hook = "PreToolUse:Bash hook error: [guard]: blocked"
        quoted_in_output = f"Exit code 1\n{by_user}\n{by_classifier}\n{by_hook}"
        self.write_log(
            "session",
            [
                self.tool_error(by_user),
                self.tool_error(by_classifier),
                self.tool_error(by_classifier),
                self.tool_error([{"type": "text", "text": by_hook}]),
                self.tool_error(by_hook),
                self.tool_error(by_hook),
                self.tool_error(quoted_in_output),
                self.user([{"type": "tool_result", "content": by_user}]),
            ],
        )
        summary = self.collect("summary")
        self.assertIn("denied by the user: 1", summary)
        self.assertIn("denied by the auto mode classifier: 2", summary)
        self.assertIn("denied by a hook: 3", summary)

    def test_summary_ranks_shell_and_slash_commands(self):
        self.write_log(
            "session",
            [
                self.user("<bash-input>git status</bash-input>"),
                self.user("<bash-input>git commit -m 'first'</bash-input>"),
                self.user("<bash-input>git commit -m 'second'</bash-input>"),
                self.user("<command-name>/clear</command-name>"),
                self.user("<command-name>/todo</command-name>"),
                # Skills put the message first and carry an origin.
                self.user(
                    "<command-message>todo</command-message>\n<command-name>/todo</command-name>",
                    origin={"kind": "human"},
                ),
            ],
        )
        summary = self.collect("summary")
        shell = summary.index("! commands: 3")
        self.assertEqual(summary[shell + 1 : shell + 3], ["  2 git commit", "  1 git status"])
        slash = summary.index("slash commands: 3")
        self.assertEqual(summary[slash + 1 : slash + 3], ["  2 /todo", "  1 /clear"])
        self.assertIn("prompts: 0", summary)

    def test_messages_show_time_project_and_text_in_order(self):
        later = self.typed("later\nsecond line", "2026-02-01T12:00:00Z")
        later["cwd"] = "/home/user/site"
        self.write_log("a-later-session", [later], directory="-home-user-site")
        self.write_log("b-earlier-session", [self.typed("earlier")])
        self.assertEqual(
            self.collect("messages"),
            [
                "2026-02-01T10:20:30Z app [typed] earlier",
                "2026-02-01T12:00:00Z site [typed] later",
                "  second line",
            ],
        )

    def test_messages_name_the_project_where_the_session_started(self):
        after_cd = self.typed("request after cd")
        after_cd["cwd"] = "/home/user/app/docs"
        self.write_log("session", [self.typed("request at the start"), after_cd])
        self.assertEqual(
            self.collect("messages"),
            [
                "2026-02-01T10:20:30Z app [typed] request at the start",
                "2026-02-01T10:20:30Z app [typed] request after cd",
            ],
        )

    def test_messages_include_slash_commands_only_with_arguments(self):
        with_arguments = "<command-name>/todo</command-name>\n<command-args>a &lt; b</command-args>"
        without_arguments = "<command-name>/clear</command-name>\n<command-args></command-args>"
        self.write_log("session", [self.user(with_arguments), self.user(without_arguments)])
        self.assertEqual(
            self.collect("messages"), ["2026-02-01T10:20:30Z app [command] /todo a < b"]
        )

    def test_period_defaults_to_the_last_14_days(self):
        self.write_log(
            "session", [self.typed("old", days_ago(15)), self.typed("recent", days_ago(13))]
        )
        result = self.run_collect("messages")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("recent", result.stdout)
        self.assertNotIn("old", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_warns_when_logs_from_the_start_may_have_been_deleted(self):
        for command in ("summary", "messages"):
            with self.subTest(command=command):
                result = self.run_collect(command, "--since", days_ago(31))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("may have been deleted", result.stderr)
                result = self.run_collect(command, "--since", days_ago(29))
                self.assertEqual(result.stderr, "")

    def test_retention_follows_the_cleanup_setting(self):
        settings = self.home / ".claude" / "settings.json"
        settings.write_text(json.dumps({"cleanupPeriodDays": 60}))
        self.assertEqual(self.run_collect("summary", "--since", days_ago(59)).stderr, "")
        result = self.run_collect("summary", "--since", days_ago(61))
        self.assertIn("may have been deleted", result.stderr)

    def test_unreadable_lines_are_skipped_with_a_warning(self):
        path = self.write_log("session", [self.typed("complete row")])
        with path.open("a") as file:
            file.write('{"type": "user", "mess')
        result = self.run_collect("summary", "--since", PERIOD_START, "--until", PERIOD_END)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("prompts: 1", result.stdout.splitlines())
        self.assertIn("skipped 1 unreadable line(s)", result.stderr)

    def test_rejects_an_invalid_date(self):
        result = self.run_collect("summary", "--since", "yesterday")
        self.assertEqual(result.returncode, 2)
        self.assertIn("yesterday", result.stderr)


if __name__ == "__main__":
    unittest.main()
