import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

SOURCE = pathlib.Path(__file__).resolve().parent.parent / "dot_claude"
STATUSLINE = SOURCE / "executable_statusline.py"
CONTEXT_HANDOFF = SOURCE / "hooks" / "executable_context-handoff.py"

GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
RESET = "\033[0m"
SEPARATOR = " │ "


class StatuslineTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = pathlib.Path(os.path.realpath(temporary.name))
        self.home = root / "home"
        self.runtime = root / "runtime"
        self.runtime.mkdir()
        # The status line calls context-handoff.py where chezmoi deploys it.
        hooks = self.home / ".claude" / "hooks"
        hooks.mkdir(parents=True)
        shutil.copy(CONTEXT_HANDOFF, hooks / "context-handoff.py")
        self.repo = root / "repo"
        self.repo.mkdir()
        self.outside = root / "outside"
        self.outside.mkdir()

    def env(self):
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("CLAUDE_PROJECT_DIR", "XDG_RUNTIME_DIR") and not key.startswith("GIT_")
        }
        env["HOME"] = str(self.home)
        env["XDG_RUNTIME_DIR"] = str(self.runtime)
        return env

    def git(self, *args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            env=self.env(),
        )

    def run_statusline(self, project_dir=None, used_percentage=None, **fields):
        project_dir = str(project_dir or self.outside)
        event = {
            "session_id": "display-session",
            "cwd": project_dir,
            "workspace": {"current_dir": project_dir, "project_dir": project_dir},
            "model": {"id": "claude-opus-5-5", "display_name": "Opus 5.5"},
            "context_window": {"used_percentage": used_percentage},
            **fields,
        }
        result = subprocess.run(
            [sys.executable, "-I", str(STATUSLINE)],
            input=json.dumps(event),
            capture_output=True,
            text=True,
            check=False,
            env=self.env(),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.rstrip("\n")

    def segments(self, line):
        return line.split(SEPARATOR)

    def test_shows_every_segment_in_order(self):
        self.git("init", "-q")
        (self.repo / "committed.txt").write_text("v1\n")
        self.git("add", "committed.txt")
        self.git("commit", "-q", "-m", "init")
        (self.repo / "staged.txt").write_text("new\n")
        self.git("add", "staged.txt")
        (self.repo / "committed.txt").write_text("v2\n")
        handoffs = self.home / ".claude" / "handoffs"
        handoffs.mkdir(parents=True)
        key = "".join(c if c.isalnum() else "-" for c in str(self.repo))
        (handoffs / f"{key}.md").write_text("pending\n")
        line = self.run_statusline(
            project_dir=self.repo,
            used_percentage=38.6,
            effort={"level": "high"},
            rate_limits={
                "five_hour": {"used_percentage": 62.4, "resets_at": 1},
                "seven_day": {"used_percentage": 41.2, "resets_at": 2},
            },
        )
        self.assertEqual(
            self.segments(line),
            [
                f"{GREEN}ctx ▓▓▓░░░░░░░ 38%{RESET}",
                "1 staged · 1 unstaged",
                "handoff pending",
                "Opus 5.5 · high",
                "5h used 62% · 7d used 41%",
            ],
        )

    def test_records_the_usage_for_the_handoff_hooks(self):
        self.run_statusline(used_percentage=55)
        record = self.runtime / "claude-context" / "display-session"
        self.assertEqual(record.read_text(), "55")

    def test_colors_the_context_by_the_handoff_threshold_and_compaction(self):
        # 50 is context-handoff's THRESHOLD; 80 leaves room to write a handoff before
        # automatic compaction at 100.
        cases = [
            (0, GREEN, "░░░░░░░░░░", "0%"),
            (49.9, GREEN, "▓▓▓▓░░░░░░", "49%"),
            (50, YELLOW, "▓▓▓▓▓░░░░░", "50%"),
            (79.9, YELLOW, "▓▓▓▓▓▓▓░░░", "79%"),
            (80, RED, "▓▓▓▓▓▓▓▓░░", "80%"),
            (100, RED, "▓▓▓▓▓▓▓▓▓▓", "100%"),
        ]
        for used, color, bar, percent in cases:
            with self.subTest(used=used):
                line = self.run_statusline(used_percentage=used)
                self.assertEqual(self.segments(line)[0], f"{color}ctx {bar} {percent}{RESET}")

    def test_shows_a_placeholder_when_the_usage_is_unknown(self):
        line = self.run_statusline(used_percentage=None)
        self.assertEqual(self.segments(line), ["ctx --", "Opus 5.5"])

    def test_counts_untracked_files_as_unstaged_and_hides_a_zero_side(self):
        self.git("init", "-q")
        (self.repo / "untracked.txt").write_text("x\n")
        (self.repo / "another.txt").write_text("x\n")
        self.assertIn("2 unstaged", self.segments(self.run_statusline(self.repo)))
        self.git("add", "untracked.txt", "another.txt")
        self.assertIn("2 staged", self.segments(self.run_statusline(self.repo)))

    def test_counts_a_staged_and_modified_file_on_both_sides(self):
        self.git("init", "-q")
        (self.repo / "file.txt").write_text("staged\n")
        self.git("add", "file.txt")
        (self.repo / "file.txt").write_text("modified again\n")
        self.assertIn("1 staged · 1 unstaged", self.segments(self.run_statusline(self.repo)))

    def test_hides_the_git_segment_for_a_clean_tree_and_outside_a_repository(self):
        self.git("init", "-q")
        for project_dir in (self.repo, self.outside):
            with self.subTest(project_dir=project_dir):
                line = self.run_statusline(project_dir, used_percentage=10)
                self.assertEqual(len(self.segments(line)), 2)

    def test_shows_only_the_rate_limit_windows_that_arrive(self):
        line = self.run_statusline(
            rate_limits={"seven_day": {"used_percentage": 41.2, "resets_at": 2}}
        )
        self.assertEqual(self.segments(line)[-1], "7d used 41%")


if __name__ == "__main__":
    unittest.main()
