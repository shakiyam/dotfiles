import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

HOOK = (
    pathlib.Path(__file__).resolve().parent.parent
    / "dot_claude"
    / "hooks"
    / "executable_context-handoff.py"
)

PROJECT = "/home/user/my.project"
# Claude Code names ~/.claude/projects/ entries by replacing every character other
# than letters and digits with "-", and the handoff files use the same key.
PROJECT_KEY = "-home-user-my-project"


class ContextHandoffTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = pathlib.Path(temporary.name)
        self.home = root / "home"
        self.home.mkdir()
        self.runtime = root / "runtime"
        self.runtime.mkdir()
        self.usage_dir = self.runtime / "claude-context"
        self.handoffs = self.home / ".claude" / "handoffs"
        self.handoff = self.handoffs / f"{PROJECT_KEY}.md"
        self.archive = self.handoffs / "archive"

    def run_hook(self, command, event):
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("CLAUDE_PROJECT_DIR", "XDG_RUNTIME_DIR")
        }
        env["HOME"] = str(self.home)
        env["XDG_RUNTIME_DIR"] = str(self.runtime)
        return subprocess.run(
            [sys.executable, "-I", str(HOOK), command],
            input=json.dumps(event),
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def statusline(self, session_id, used_percentage):
        return self.run_hook(
            "statusline",
            {"session_id": session_id, "context_window": {"used_percentage": used_percentage}},
        )

    def prompt(self, session_id):
        return self.run_hook(
            "prompt",
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": session_id,
                "cwd": PROJECT,
                "prompt": "next",
            },
        )

    def session(self, source, session_id="new-session"):
        return self.run_hook(
            "session",
            {
                "hook_event_name": "SessionStart",
                "session_id": session_id,
                "source": source,
                "cwd": PROJECT,
            },
        )

    def additional_context(self, result, event_name):
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], event_name)
        return output["additionalContext"]

    def test_statusline_shows_and_records_the_usage(self):
        result = self.statusline("busy-session", 42.4)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ctx 42%")
        self.assertEqual((self.usage_dir / "busy-session").read_text(), "42.4")

    def test_statusline_shows_a_placeholder_and_keeps_the_record_when_usage_is_null(self):
        # Early in a session used_percentage is null; the last known value stays.
        self.statusline("busy-session", 61)
        result = self.statusline("busy-session", None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ctx --")
        self.assertEqual((self.usage_dir / "busy-session").read_text(), "61")

    def test_prompt_asks_for_a_handoff_at_the_threshold(self):
        self.statusline("long-session", 50)
        context = self.additional_context(self.prompt("long-session"), "UserPromptSubmit")
        self.assertIn("50%", context)
        self.assertIn("/clear", context)
        self.assertIn(str(self.handoff), context)

    def test_prompt_stays_silent_below_the_threshold(self):
        self.statusline("short-session", 49.9)
        result = self.prompt("short-session")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_prompt_stays_silent_without_a_usage_record(self):
        result = self.prompt("unknown-session")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_session_names_the_handoff_path_when_there_is_no_handoff(self):
        context = self.additional_context(self.session("startup"), "SessionStart")
        self.assertIn(str(self.handoff), context)
        self.assertFalse(self.archive.exists())

    def test_session_loads_and_archives_the_handoff_on_startup_and_clear(self):
        for source in ("startup", "clear"):
            with self.subTest(source=source):
                self.handoffs.mkdir(parents=True, exist_ok=True)
                self.handoff.write_text(f"handoff body for {source}\n")
                context = self.additional_context(self.session(source), "SessionStart")
                self.assertIn(f"handoff body for {source}", context)
                self.assertFalse(self.handoff.exists())
                archived = [path.read_text() for path in self.archive.iterdir()]
                self.assertIn(f"handoff body for {source}\n", archived)

    def test_session_leaves_the_handoff_on_resume_compact_and_fork(self):
        # These sources continue a conversation, so a pending handoff is not theirs.
        self.handoffs.mkdir(parents=True)
        self.handoff.write_text("pending handoff\n")
        for source in ("resume", "compact", "fork"):
            with self.subTest(source=source):
                context = self.additional_context(self.session(source), "SessionStart")
                self.assertNotIn("pending handoff", context)
                self.assertEqual(self.handoff.read_text(), "pending handoff\n")
        self.assertFalse(self.archive.exists())

    def test_session_points_to_the_archive_for_a_long_handoff(self):
        # Claude Code cuts hook output over 10,000 characters down to 2,000, so a long
        # handoff goes to Claude as the archived path to read instead.
        self.handoffs.mkdir(parents=True)
        self.handoff.write_text("x" * 12000)
        context = self.additional_context(self.session("clear"), "SessionStart")
        self.assertNotIn("x" * 100, context)
        (archived,) = self.archive.iterdir()
        self.assertIn(str(archived), context)
        self.assertEqual(archived.read_text(), "x" * 12000)

    def test_session_forgets_the_usage_when_the_context_restarts(self):
        # After /compact, or /clear if it keeps the session ID, the record still holds
        # the usage from before until the status line updates, which would ask for a
        # handoff on the next prompt.
        for source in ("startup", "clear", "compact"):
            with self.subTest(source=source):
                self.statusline("restarted-session", 80)
                self.session(source, session_id="restarted-session")
                self.assertFalse((self.usage_dir / "restarted-session").exists())
                self.assertEqual(self.prompt("restarted-session").stdout, "")

    def test_session_keeps_the_usage_on_resume_and_fork(self):
        for source in ("resume", "fork"):
            with self.subTest(source=source):
                self.statusline("continued-session", 80)
                self.session(source, session_id="continued-session")
                self.assertTrue((self.usage_dir / "continued-session").exists())

    def test_session_removes_usage_records_older_than_a_week(self):
        self.statusline("stale-session", 70)
        self.statusline("fresh-session", 70)
        eight_days_ago = time.time() - 8 * 24 * 60 * 60
        os.utime(self.usage_dir / "stale-session", (eight_days_ago, eight_days_ago))
        self.session("startup")
        self.assertFalse((self.usage_dir / "stale-session").exists())
        self.assertTrue((self.usage_dir / "fresh-session").exists())


if __name__ == "__main__":
    unittest.main()
